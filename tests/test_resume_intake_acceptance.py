"""Offline acceptance through the CLI and real imaplib parser, with in-memory I/O."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from threading import Event

import pytest

from rn.resume_intake import __main__ as cli, mail_client


PDF = b"%PDF-1.7\r\n%%EOF\r\n"


def _resume_mail(uid):
    message = EmailMessage()
    message["Message-ID"] = f"<private-{uid}@example.invalid>"
    message["From"] = "private-sender@service.bosszhipin.com"
    message["Subject"] = f"私密主题 {uid}【BOSS直聘】应聘"
    message.set_content("private-body")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename=f"模拟简历-{uid}.pdf")
    return message.as_bytes(policy=policy.SMTP)


class Mailbox:
    def __init__(self):
        self.messages = {}
        self.seen = {}
        self.sessions = []
        self.on_body = None
        self.announce_uidnext = True
        self.received_at = datetime.now(timezone.utc)

    def add(self, uid, *, seen=False):
        self.messages[uid] = _resume_mail(uid)
        self.seen[uid] = seen

    def open(self, client, host, port, timeout):
        client.host, client.port = host, port
        wire = Wire(self)
        self.sessions.append(wire)
        client.file = wire
        client.sock = wire


class Wire:
    """Give imaplib tagged lines and literals without creating a socket."""

    def __init__(self, mailbox):
        self.mailbox = mailbox
        self.commands = []
        self.selected = False
        self.buffer = bytearray(b"* OK Mock IMAP mailbox\r\n")

    def readline(self, size):
        end = self.buffer.find(b"\n", 0, size)
        return self.read(end + 1 if end >= 0 else size)

    def read(self, size):
        chunk = bytes(self.buffer[:size])
        del self.buffer[:size]
        return chunk

    def sendall(self, raw):
        tag, command = raw.removesuffix(b"\r\n").split(b" ", 1)
        if not command.startswith(b"LOGIN "):
            self.commands.append(command)
        reply = self._reply(command)
        self.buffer.extend(reply + tag + b" OK done\r\n")

    def _reply(self, command):
        if command == b"CAPABILITY":
            return b"* CAPABILITY IMAP4rev1\r\n"
        if command.startswith(b"LOGIN "):
            return b""
        if command == b'EXAMINE "INBOX"':
            self.selected = True
            uidnext = max(self.mailbox.messages, default=0) + 1
            announce_uidnext = f"* OK [UIDNEXT {uidnext}] Mock next UID\r\n" if self.mailbox.announce_uidnext else ""
            return (
                f"* {len(self.mailbox.messages)} EXISTS\r\n"
                "* OK [UIDVALIDITY 78] Mock epoch\r\n"
                f"{announce_uidnext}"
                "* OK [READ-ONLY] Mock readonly\r\n"
            ).encode()
        if command == b"LOGOUT":
            return b"* BYE Mock logout\r\n"

        assert self.selected
        uid_only = re.fullmatch(rb"FETCH (\d+) \(UID\)", command)
        if uid_only:
            sequence = int(uid_only[1])
            uid = sorted(self.mailbox.messages)[sequence - 1]
            return b"* %d FETCH (UID %d)\r\n" % (sequence, uid)
        search = re.fullmatch(rb"UID SEARCH UID (\d+):(\d+)(?: SINCE .+)?", command)
        if search:
            start, end = map(int, search.groups())
            found = b" ".join(str(uid).encode() for uid in sorted(self.mailbox.messages) if start <= uid <= end)
            return b"* SEARCH" + (b" " + found if found else b"") + b"\r\n"
        batch = re.fullmatch(rb"UID FETCH ([0-9,]+) \(UID INTERNALDATE\)", command)
        if batch and b"," in batch[1]:
            now = self.mailbox.received_at
            month = mail_client.IMAP_MONTHS[now.month - 1]
            return b"".join(
                f'* 1 FETCH (UID {uid} INTERNALDATE "{now.day:02}-{month}-{now.year} {now:%H:%M:%S} +0000")\r\n'.encode()
                for uid in map(int,batch[1].split(b",")) if uid in self.mailbox.messages
            )
        fetch = re.fullmatch(rb"UID FETCH (\d+) \(UID (.+)\)", command)
        assert fetch is not None, f"Unexpected non-readonly command {command!r}"
        uid = int(fetch[1])
        payload = self.mailbox.messages.get(uid)
        if payload is None:
            return b""
        field = fetch[2]
        if field == b"FLAGS":
            flags = b"\\Seen" if self.mailbox.seen[uid] else b""
            return b"* 1 FETCH (UID %d FLAGS (%s))\r\n" % (uid, flags)
        if field == b"INTERNALDATE":
            now = self.mailbox.received_at
            month = mail_client.IMAP_MONTHS[now.month - 1]
            return f'* 1 FETCH (UID {uid} INTERNALDATE "{now.day:02}-{month}-{now.year} {now:%H:%M:%S} +0000")\r\n'.encode()
        if field == b"RFC822.SIZE":
            return b"* 1 FETCH (UID %d RFC822.SIZE %d)\r\n" % (uid, len(payload))
        if field == b"BODYSTRUCTURE":
            parsed = BytesParser(policy=policy.SMTP).parsebytes(payload)
            leaves = b"".join(b'("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" 100 NIL NIL NIL)' for _ in parsed.iter_parts())
            return b"* 1 FETCH (UID %d BODYSTRUCTURE (" % uid + leaves + b' "MIXED" NIL NIL))\r\n'
        section = re.fullmatch(rb"BODY.PEEK\[([A-Z0-9.]+)\]", field)
        if section:
            name = section[1]
            if name == b"HEADER":
                data = payload.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            else:
                parsed = BytesParser(policy=policy.SMTP).parsebytes(payload)
                part = list(parsed.iter_parts())[int(name.split(b".")[0])-1].as_bytes(policy=policy.SMTP)
                headers, body = part.split(b"\r\n\r\n", 1)
                data = headers + b"\r\n\r\n" if name.endswith(b".MIME") else body
            return b"* 1 FETCH (UID %d BODY[%s] {%d}\r\n" % (uid, name, len(data)) + data + b")\r\n"
        assert field == b"BODY.PEEK[]<0.%d>" % len(payload)
        if self.mailbox.on_body:
            self.mailbox.on_body(uid)
        return b"* 1 FETCH (BODY[]<0> {%d}\r\n" % len(payload) + payload + b" UID %d)\r\n" % uid

    def shutdown(self, how):
        pass

    def close(self):
        pass


@pytest.fixture
def verified_mailbox(monkeypatch, tmp_path):
    # Historical SQLite contract only. The production CLI is covered by test_intake_p2.
    from rn.resume_intake import scheduler, sample
    monkeypatch.setattr(cli, "run_worker", scheduler.run_worker)
    monkeypatch.setattr(cli, "collect_sample", sample.collect_sample)
    for key in tuple(cli.os.environ):
        if key.startswith(("MAILBOX_", "RESUME_INTAKE_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("MAILBOX_IMAP_HOST", "mock.example.invalid")
    monkeypatch.setenv("MAILBOX_USERNAME", "private-login@example.invalid")
    monkeypatch.setenv("MAILBOX_PASSWORD", "private-mock-password")
    monkeypatch.setenv("RESUME_INTAKE_ENABLED", "true")
    monkeypatch.setenv("RESUME_INTAKE_STATE_DB", str(tmp_path / "worker.sqlite3"))
    monkeypatch.setenv("RESUME_INTAKE_STORAGE_DIR", str(tmp_path / "worker-store"))
    monkeypatch.setenv("RESUME_INTAKE_LOCK_DIR", str(tmp_path / "locks"))
    mailbox = Mailbox()
    monkeypatch.setattr(mail_client.BoundedImapSSL, "open", lambda client, *args: mailbox.open(client, *args))
    return mailbox


def _query(path, sql):
    with closing(sqlite3.connect(path)) as database:
        return database.execute(sql).fetchall()


def _assert_no_private_metadata(output):
    for marker in ("private-", "example.invalid", "私密主题", "模拟简历"):
        assert marker not in output


@pytest.mark.parametrize("announce_uidnext", [True, False])
def test_cli_history_restart_and_watch_share_checkpoint_and_deduplicate(
    verified_mailbox, monkeypatch, tmp_path, capsys, announce_uidnext,
):
    mailbox = verified_mailbox
    mailbox.announce_uidnext = announce_uidnext
    mailbox.add(1)
    mailbox.add(2, seen=True)
    assert cli.main(["--check"]) == 0
    assert capsys.readouterr().out == "IMAP_CHECK_OK\n"
    assert not (tmp_path / "worker.sqlite3").exists()
    assert not (tmp_path / "worker-store").exists()
    probes = [command for command in mailbox.sessions[-1].commands if b"FETCH" in command]
    assert probes == ([] if announce_uidnext else [b"FETCH 2 (UID)"])

    assert cli.main(["--once", "--initialize-history"]) == 0
    history = capsys.readouterr().out
    assert "phase=history scanned_through=2 queued=2" in history and "complete=2" in history
    _assert_no_private_metadata(history)

    class TwoPolls(Event):
        waits = 0
        now = 0

        def wait(self, timeout=None):
            assert timeout == 3600
            self.waits += 1
            self.now += timeout
            if self.waits == 1:
                mailbox.add(3)
            else:
                self.set()
            return self.is_set()

    watch_clock = TwoPolls()
    worker = cli.run_worker
    monkeypatch.setattr(cli, "stop_on_signals", lambda: nullcontext(watch_clock))
    monkeypatch.setattr(cli, "run_worker", lambda *args, **kwargs: worker(
        *args, **kwargs, monotonic_time=lambda: watch_clock.now,
    ))
    assert cli.main(["--watch"]) == 0
    watch = capsys.readouterr().out
    assert "phase=follow_up scanned_through=2 queued=0" in watch
    assert "phase=follow_up scanned_through=3 queued=1" in watch
    _assert_no_private_metadata(watch)

    db = tmp_path / "worker.sqlite3"
    assert _query(db, "SELECT history_upper_uid, scanned_through FROM mailbox_epoch") == [(2, 3)]
    assert _query(db, "SELECT uid, status, attempt_count FROM mail_message ORDER BY uid") == [
        (1, "complete", 1), (2, "complete", 1), (3, "complete", 1),
    ]
    assert _query(db, "SELECT COUNT(*), COUNT(DISTINCT sha256) FROM attachment") == [(3, 1)]
    assert _query(db, "SELECT COUNT(*) FROM blob") == [(1,)]
    assert mailbox.seen == {1: False, 2: True, 3: False}
    assert len([entry for entry in (tmp_path / "worker-store").rglob("*") if entry.is_file()]) == 1


@pytest.mark.parametrize("seen", [False, True])
def test_sample_uses_single_uid_and_keeps_formal_state_and_logs_private(
    verified_mailbox, tmp_path, monkeypatch, capsys, seen,
):
    mailbox = verified_mailbox
    mailbox.add(1)
    assert cli.main(["--once", "--initialize-history"]) == 0
    capsys.readouterr()
    formal_db = tmp_path / "worker.sqlite3"
    baseline = formal_db.read_bytes()
    mailbox.add(2, seen=seen)
    mailbox.add(3)
    monkeypatch.setenv("RESUME_INTAKE_ENABLED", "false")

    sample = tmp_path / "sample"
    assert cli.main(["--sample-uid", "2", "--sample-dir", str(sample)]) == 0
    output = capsys.readouterr().out
    assert output == "IMAP_SAMPLE_CHECK seen=unchanged complete=1 skipped=0 retry=0 source_missing=0\n"
    _assert_no_private_metadata(output)
    assert formal_db.read_bytes() == baseline
    assert _query(sample / "state.sqlite3", "SELECT uid, status FROM mail_message") == [(2, "complete")]
    commands = mailbox.sessions[-1].commands
    assert [command for command in commands if b"FETCH" in command] == [
        b"UID FETCH 2 (UID FLAGS)",
        b"UID FETCH 2 (UID INTERNALDATE)",
        b"UID FETCH 2 (UID RFC822.SIZE)",
        b"UID FETCH 2 (UID BODY.PEEK[]<0.%d>)" % len(mailbox.messages[2]),
        b"UID FETCH 2 (UID FLAGS)",
    ]
    assert not any(b"SEARCH" in command for command in commands)
    assert mailbox.seen == {1: False, 2: seen, 3: False}


def test_sample_rejects_reused_directory_and_formal_storage_before_imap(verified_mailbox, tmp_path, capsys):
    for destination, expected in (
        (tmp_path / "worker-store" / "sample", "INTAKE_SAMPLE_DIR_OVERLAPS_WORKER"),
        (tmp_path / "worker.sqlite3", "INTAKE_SAMPLE_DIR_OVERLAPS_WORKER"),
    ):
        assert cli.main(["--sample-uid", "7", "--sample-dir", str(destination)]) == 2
        assert capsys.readouterr().err.strip() == expected
    existing = tmp_path / "existing"
    existing.mkdir()
    assert cli.main(["--sample-uid", "7", "--sample-dir", str(existing)]) == 2
    assert capsys.readouterr().err.strip() == "INTAKE_SAMPLE_DIR_MUST_BE_NEW"
    assert verified_mailbox.sessions == []
    assert list(existing.iterdir()) == []


def test_sample_reports_seen_change_without_reporting_private_values(verified_mailbox, tmp_path, capsys):
    verified_mailbox.add(3)
    verified_mailbox.on_body = lambda uid: verified_mailbox.seen.__setitem__(uid, True)
    sample = tmp_path / "sample"
    assert cli.main(["--sample-uid", "3", "--sample-dir", str(sample)]) == 1
    assert capsys.readouterr() == ("", "INTAKE_SAMPLE_SEEN_CHANGED\n")
    assert not (tmp_path / "worker.sqlite3").exists()


def test_missing_sample_uid_does_not_fetch_other_mail(verified_mailbox, tmp_path, capsys):
    verified_mailbox.add(1)
    sample = tmp_path / "missing"
    assert cli.main(["--sample-uid", "9", "--sample-dir", str(sample)]) == 1
    assert capsys.readouterr() == ("", "INTAKE_SAMPLE_UID_UNAVAILABLE\n")
    assert [command for command in verified_mailbox.sessions[0].commands if b"FETCH" in command] == [
        b"UID FETCH 9 (UID FLAGS)",
    ]
    assert not (tmp_path / "worker.sqlite3").exists()
    assert not (sample / "state.sqlite3").exists()


def test_real_collection_filters_headers_and_mime_before_payload(verified_mailbox, tmp_path, capsys):
    mailbox = verified_mailbox
    for uid, sender, subject in (
        (1, "private@untrusted.example.invalid", "【BOSS直聘】应聘"),
        (2, "private@mail.server.jysd.cn", "职位申请"),
    ):
        message = EmailMessage()
        message["From"], message["Subject"] = sender, subject
        message.set_content("body")
        message.add_attachment(PDF, maintype="application", subtype="pdf", filename="会议通知.pdf")
        message.add_attachment(PDF, maintype="application", subtype="pdf", filename="职位申请.pdf")
        mailbox.messages[uid] = message.as_bytes(policy=policy.SMTP)
        mailbox.seen[uid] = False
    assert cli.main(["--once", "--initialize-history"]) == 0
    assert _query(tmp_path / "worker.sqlite3", "SELECT uid,status FROM mail_message ORDER BY uid") == [(1, "skipped"), (2, "complete")]
    assert _query(tmp_path / "worker.sqlite3", "SELECT part_number,status FROM attachment ORDER BY part_number") == [("2", "unsupported"), ("3", "stored")]
    commands = mailbox.sessions[-1].commands
    assert b"UID FETCH 1 (UID BODYSTRUCTURE)" not in commands
    assert b"UID FETCH 2 (UID BODY.PEEK[2])" not in commands
    assert b"UID FETCH 2 (UID BODY.PEEK[3])" in commands
    assert not any(b"BODY.PEEK[]" in command for command in commands)
    assert mailbox.seen == {1: False, 2: False}


def test_changed_uid_with_same_message_identity_reuses_payload(verified_mailbox, tmp_path):
    mailbox = verified_mailbox
    mailbox.add(1)
    assert cli.main(["--once", "--initialize-history"]) == 0
    mailbox.messages[2] = mailbox.messages[1]
    mailbox.seen[2] = False
    assert cli.main(["--once"]) == 0
    assert _query(tmp_path / "worker.sqlite3", "SELECT count(*),count(DISTINCT sha256) FROM attachment") == [(2, 1)]
    commands = mailbox.sessions[-1].commands
    assert b"UID FETCH 2 (UID BODY.PEEK[HEADER])" in commands
    assert b"UID FETCH 2 (UID BODYSTRUCTURE)" not in commands
    assert not any(b"BODY.PEEK[2]" in command for command in commands)


def test_same_epoch_archive_uid_remap_recovers_and_only_fetches_new_payload(verified_mailbox, tmp_path, capsys):
    mailbox = verified_mailbox
    mailbox.announce_uidnext = False
    for uid in (7881, 9754, 9934):
        mailbox.add(uid)
    assert cli.main(["--once", "--initialize-history"]) == 0
    capsys.readouterr()
    earlier = dict(mailbox.messages)
    # Same UIDVALIDITY, two remapped messages (including a reused old UID)
    # and a genuinely new message with a UID below the former watermark.
    mailbox.messages = {7881: earlier[9754], 8061: earlier[9934]}
    mailbox.seen = {7881: False, 8061: True}
    mailbox.add(8100)
    assert cli.main(["--once"]) == 0
    assert "phase=recovery scanned_through=8100 queued=3" in capsys.readouterr().out
    db = tmp_path / "worker.sqlite3"
    assert _query(db, "SELECT uid,status FROM mail_message ORDER BY uid") == [
        (7881,"complete"), (8061,"complete"), (8100,"complete"),
    ]
    assert _query(db, "SELECT uid FROM recovered_mail ORDER BY uid") == [(7881,), (9754,), (9934,)]
    assert _query(db, "SELECT count(*) FROM recovered_attachment") == [(3,)]
    assert _query(db, "SELECT reason,outcome FROM uid_recovery") == [("UID_APPEARED_BELOW_CURSOR","scanned")]
    payload_commands = [c for c in mailbox.sessions[-1].commands if re.search(rb"BODY.PEEK\[\d+(?:\.\d+)*\]", c)]
    assert payload_commands == [b"UID FETCH 8100 (UID BODY.PEEK[2])"]
    assert _query(db, "SELECT count(*) FROM blob") == [(1,)]
    assert mailbox.seen == {7881: False, 8061: True, 8100: False}
    assert cli.main(["--once"]) == 0
    assert "phase=follow_up" in capsys.readouterr().out
    assert not any(b"BODY.PEEK" in command for command in mailbox.sessions[-1].commands)
