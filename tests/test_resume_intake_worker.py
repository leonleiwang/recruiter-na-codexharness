import imaplib
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from email.message import EmailMessage
from email import policy
from email.parser import BytesParser
from pathlib import Path
from threading import Event
from unittest.mock import Mock, call

import pytest

from rn.resume_intake import mail_client, scheduler
from rn.resume_intake.__main__ import main
from rn.resume_intake.collector import CollectionSummary
from rn.resume_intake.config import load_config
from rn.resume_intake.mail_client import BoundedImapSSL, ImapCheckError, ImapTransportError
from rn.resume_intake.pipeline import ScanSummary, scan_once
from rn.resume_intake.state import ScanStateError


class Clock(Event):
    def __init__(self, stop_on_wait=None):
        super().__init__()
        self.now = 0
        self.waits = []
        self.stop_on_wait = stop_on_wait

    def wait(self, seconds=None):
        assert seconds is not None
        self.waits.append(seconds)
        if self.stop_on_wait == len(self.waits):
            self.set()
        if not self.is_set():
            self.now += seconds
        return self.is_set()


@pytest.fixture
def worker_env(tmp_path):
    return {
        "MAILBOX_IMAP_HOST": "imap.example.invalid",
        "MAILBOX_USERNAME": "synthetic@example.invalid",
        "MAILBOX_PASSWORD": "mock-auth-value",
        "RESUME_INTAKE_ENABLED": "true",
        "RESUME_INTAKE_STORAGE_DIR": str(tmp_path / "store"),
        "RESUME_INTAKE_STATE_DB": str(tmp_path / "state.sqlite3"),
        "RESUME_INTAKE_LOCK_DIR": str(tmp_path / "locks"),
    }


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    monkeypatch.setattr(mail_client, "BoundedImapSSL", Mock(side_effect=AssertionError("Unexpected IMAP connection")))


def _summary():
    return ScanSummary("follow_up", 1, 1, 0, collection=CollectionSummary(1, 0, 0, 0))


def _run(config, clock, *, once=False, initialize=False):
    return scheduler.run_worker(
        config, once=once, initialize_history=initialize, stop=clock, monotonic_time=lambda: clock.now,
    )


def _mock_session(raw, uid=1, *, max_size=None):
    session = Mock()
    session.login.return_value = ("OK", [b"authenticated"])
    session.select.return_value = ("OK", [b"1"])
    responses = {"UIDNEXT": [str(uid + 1).encode()]}
    responses["UIDVALIDITY"] = [b"17"]
    session.response.side_effect = lambda code: (code, responses.pop(code, [None]))
    length = len(raw) if max_size is None else max_size
    now = datetime.now(timezone.utc)
    internaldate = f"{now.day:02}-{mail_client.IMAP_MONTHS[now.month - 1]}-{now.year} {now:%H:%M:%S} +0000"

    def imap_uid(command, *arguments):
        if command == "SEARCH":
            return "OK", [str(uid).encode()]
        _, request = arguments
        if request == "(UID INTERNALDATE)":
            return "OK", [f'1 (UID {uid} INTERNALDATE "{internaldate}")'.encode()]
        if request == "(UID RFC822.SIZE)":
            return "OK", [f"1 (UID {uid} RFC822.SIZE {length})".encode()]
        if request == "(UID BODYSTRUCTURE)":
            message = BytesParser(policy=policy.SMTP).parsebytes(raw)
            parts = b"".join(b'("APPLICATION" "OCTET-STREAM" NIL NIL NIL "BASE64" 100 NIL NIL NIL)' for _ in message.iter_parts())
            return "OK", [f"1 (UID {uid} BODYSTRUCTURE (".encode()+parts+b' "MIXED" NIL NIL))']
        section = re.fullmatch(r"\(UID BODY.PEEK\[([A-Z0-9.]+)\]\)", request)
        if section:
            name = section[1]
            message = BytesParser(policy=policy.SMTP).parsebytes(raw)
            if name == "HEADER":
                if not raw:
                    message["From"] = "mock@service.bosszhipin.com"
                    message["Subject"] = "【BOSS直聘】应聘"
                data = message.as_bytes(policy=policy.SMTP).split(b"\r\n\r\n",1)[0]+b"\r\n\r\n"
            else:
                part = list(message.iter_parts())[int(name.split(".")[0])-1].as_bytes(policy=policy.SMTP)
                header, body = part.split(b"\r\n\r\n",1)
                data = header+b"\r\n\r\n" if name.endswith(".MIME") else body
            return "OK", [(f"1 (BODY[{name}] {{{len(data)}}}".encode(),data), f" UID {uid})".encode()]
        if request == f"(UID BODY.PEEK[]<0.{length}>)":
            assert session.literal_budget == length
            # imaplib returns the trailer separately. The UID may appear after the literal.
            return "OK", [(f"1 (BODY[]<0> {{{len(raw)}}}".encode(), raw), f" UID {uid})".encode()]
        raise AssertionError(request)

    session.uid.side_effect = imap_uid
    return session


def test_once_captures_synthetic_mime_over_peek_and_records_attachment(worker_env, monkeypatch, capsys):
    monkeypatch.setattr("rn.resume_intake.__main__.run_worker", scheduler.run_worker)
    for name, value in worker_env.items():
        monkeypatch.setenv(name, value)
    message = EmailMessage()
    message["From"] = "mock@service.bosszhipin.com"
    message["Subject"] = "【BOSS直聘】应聘"
    payload = b"%PDF-1.7\n%%EOF\n"
    message.set_content("Synthetic data")
    message.add_attachment(payload, maintype="application", subtype="pdf", filename="模拟.pdf")
    raw = message.as_bytes()
    session = _mock_session(raw)
    monkeypatch.setattr(mail_client, "BoundedImapSSL", Mock(return_value=session))

    assert main(["--once", "--initialize-history"]) == 0
    assert "complete=1 skipped=0 retry=0" in capsys.readouterr().out
    session.select.assert_called_once_with('"INBOX"', readonly=True)
    assert session.uid.call_args_list[-1] == call("FETCH", "1", "(UID BODY.PEEK[2])")
    assert call("FETCH", "1", "(UID RFC822.SIZE)") in session.uid.call_args_list
    assert session.literal_budget == 0
    with closing(sqlite3.connect(worker_env["RESUME_INTAKE_STATE_DB"])) as db:
        assert db.execute("SELECT original_filename, status FROM attachment").fetchall() == [("模拟.pdf", "stored")]
    [path] = [path for path in Path(worker_env["RESUME_INTAKE_STORAGE_DIR"]).rglob("*") if path.is_file()]
    assert path.read_bytes() == payload


def test_oversize_message_is_skipped_without_body_request(worker_env, monkeypatch):
    config = load_config({**worker_env, "RESUME_INTAKE_MAX_MESSAGE_BYTES": str(10 * 1024**2)})
    session = _mock_session(b"", max_size=config.max_message_bytes + 1)
    monkeypatch.setattr(mail_client, "BoundedImapSSL", Mock(return_value=session))

    assert _run(config, Clock(), once=True, initialize=True) == 0
    assert session.uid.call_args_list[-1] == call("FETCH", "1", "(UID RFC822.SIZE)")
    with closing(sqlite3.connect(config.state_db)) as db:
        assert db.execute("SELECT status, error_code FROM mail_message").fetchall() == [("skipped", "MESSAGE_TOO_LARGE")]
        assert db.execute("SELECT * FROM blob").fetchall() == []


def test_wire_literal_guard_rejects_before_reading(monkeypatch):
    raw_read = Mock(return_value=b"x")
    monkeypatch.setattr(imaplib.IMAP4_SSL, "read", raw_read)
    # __new__ intentionally leaves the instance unconnected.
    guarded = BoundedImapSSL.__new__(BoundedImapSSL)
    guarded.literal_budget = 2
    assert guarded.read(1) == b"x"
    with pytest.raises(imaplib.IMAP4.abort, match="IMAP_LITERAL_LIMIT_EXCEEDED"):
        guarded.read(2)
    raw_read.assert_called_once_with(1)


@pytest.mark.parametrize(
    "bad_response",
    [
        ("OK", [(b"1 (BODY[]<0> {4}", b"short"), b" UID 2)"]),
        ("OK", [(b"1 (BODY[]<0> {4}", b"data"), b" UID 1)"]),
    ],
)
def test_bad_body_length_or_uid_is_not_published(bad_response):
    session = _mock_session(b"data", uid=2)
    client = mail_client.ImapClient(session, "INBOX")
    snap = client.select_folder()
    original = session.uid.side_effect
    session.uid.side_effect = lambda command, *args: (
        bad_response if args[-1] == "(UID BODY.PEEK[]<0.4>)" else original(command, *args)
    )
    with pytest.raises(ImapCheckError, match="IMAP_INVALID_MESSAGE_BODY"):
        client.fetch_raw(snap.uidvalidity, 2, max_bytes=4)


def test_retry_is_bounded_and_reuses_first_initialization_timestamp(worker_env, monkeypatch, capsys):
    config = load_config(worker_env)
    clock = Clock()
    scan = Mock(side_effect=[ImapTransportError("IMAP_CONNECTION_LOST")] * 3)
    monkeypatch.setattr(scheduler, "scan_once", scan)

    assert _run(config, clock, once=True, initialize=True) == 1
    assert scan.call_count == 3
    assert clock.waits == [5, 15]
    assert len({entry.kwargs["initialization_time"] for entry in scan.call_args_list}) == 1
    assert capsys.readouterr().err.splitlines() == ["IMAP_CONNECTION_LOST"] * 3


def test_wire_disconnect_after_scan_reconnects_and_finishes_pending_attachment(worker_env, monkeypatch):
    config = load_config(worker_env)
    mail = EmailMessage()
    mail["From"] = "mock@service.bosszhipin.com"
    mail["Subject"] = "【BOSS直聘】应聘"
    mail.add_attachment(b"%PDF-1.7\n", maintype="application", subtype="pdf", filename="mock.pdf")
    raw = mail.as_bytes()
    failed, recovered = _mock_session(raw), _mock_session(raw)
    original = failed.uid.side_effect

    def fail_download(command, *arguments):
        if "BODY.PEEK" in arguments[-1]:
            raise imaplib.IMAP4.abort("synthetic disconnect")
        return original(command, *arguments)

    failed.uid.side_effect = fail_download
    factory = Mock(side_effect=[failed, recovered])
    monkeypatch.setattr(mail_client, "BoundedImapSSL", factory)
    clock = Clock()

    assert _run(config, clock, once=True, initialize=True) == 0
    assert factory.call_count == 2
    assert clock.waits == [5]
    failed.shutdown.assert_called_once()
    recovered.uid.assert_any_call("FETCH", "1", "(UID BODY.PEEK[1])")
    with closing(sqlite3.connect(config.state_db)) as db:
        assert db.execute("SELECT status, attempt_count FROM mail_message").fetchall() == [("complete", 1)]
        assert db.execute("SELECT COUNT(*) FROM attachment").fetchone() == (1,)


def test_persistent_auth_failure_waits_for_next_hour_without_reconnect(worker_env, monkeypatch, capsys):
    config = load_config(worker_env)
    config.state_db.touch()
    clock = Clock(stop_on_wait=2)
    times = []

    def rejected(*args, **kwargs):
        times.append(clock.now)
        raise ImapCheckError("IMAP_AUTH_FAILED")

    monkeypatch.setattr(scheduler, "scan_once", rejected)
    assert _run(config, clock) == 0
    assert times == [0, 3600]
    assert clock.waits == [3600, 3600]
    assert capsys.readouterr().err.splitlines() == ["IMAP_AUTH_FAILED"] * 2


def test_long_round_skips_overdue_times_and_stop_interrupts_wait(worker_env, monkeypatch):
    config = load_config(worker_env)
    config.state_db.touch()
    clock = Clock(stop_on_wait=2)
    starts = []

    def sync(*args, **kwargs):
        starts.append(clock.now)
        if len(starts) == 1:
            clock.now += 4000
        return _summary()

    monkeypatch.setattr(scheduler, "scan_once", sync)
    assert _run(config, clock) == 0
    assert starts == [0, 7200]
    assert clock.waits == [3200, 3600]


def test_signal_handlers_request_stop_and_restore_previous_handlers(monkeypatch):
    signals = (scheduler.signal.SIGINT, scheduler.signal.SIGTERM)
    saved = {signum: object() for signum in signals}
    registered = saved.copy()

    def register(signum, handler):
        previous = registered[signum]
        registered[signum] = handler
        return previous

    monkeypatch.setattr(scheduler.signal, "signal", register)
    with scheduler.stop_on_signals() as stop:
        for signum in signals:
            stop.clear()
            registered[signum](signum, None)
            assert stop.is_set()
    assert registered == saved


def test_stop_inside_scan_preserves_checkpoint_for_next_run(worker_env, monkeypatch):
    config = load_config(worker_env)
    stop = Event()
    session = _mock_session(b"unused")
    original = session.uid.side_effect

    def stop_during_fetch(command, *arguments):
        response = original(command, *arguments)
        if arguments[-1] == "(UID INTERNALDATE)":
            stop.set()
        return response

    session.uid.side_effect = stop_during_fetch
    monkeypatch.setattr(mail_client, "BoundedImapSSL", Mock(return_value=session))
    scan = scan_once(config, initialize_history=True, collect=True, stop_requested=stop.is_set)
    assert scan.scanned_through == 0
    assert scan.collection is None
    with closing(sqlite3.connect(config.state_db)) as db:
        assert db.execute("SELECT scanned_through FROM mailbox_epoch").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM mail_message").fetchone() == (0,)


def test_other_process_blocks_same_mailbox_and_exit_releases_lock(worker_env):
    config = load_config(worker_env)
    script = """
from pathlib import Path
import sys
from rn.resume_intake.config import MailboxConfig
from rn.resume_intake.scheduler import mailbox_lock
mailbox = MailboxConfig("different-alias", "IMAP.EXAMPLE.INVALID", 993, "synthetic@example.invalid", "mock", "Archive")
with mailbox_lock(mailbox, Path(sys.argv[1])):
    print("LOCKED", flush=True)
    sys.stdin.read()
"""
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(config.lock_dir)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((
            str(Path(__file__).resolve().parents[1] / "runtime"), os.environ.get("PYTHONPATH", ""),
        ))},
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "LOCKED"
        with pytest.raises(ScanStateError, match="INTAKE_MAILBOX_LOCKED"):
            with scheduler.mailbox_lock(config.mailbox, config.lock_dir):
                pytest.fail("another folder or alias must use the same process lock")
        with scheduler.mailbox_lock(replace(config.mailbox, username="other@example.invalid"), config.lock_dir):
            pass
    finally:
        child.kill()
        child.communicate(timeout=10)
    with scheduler.mailbox_lock(config.mailbox, config.lock_dir):
        pass
