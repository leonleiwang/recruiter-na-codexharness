import imaplib
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import Mock, call
from zoneinfo import ZoneInfo

import pytest

from rn.resume_intake import mail_client
from rn.resume_intake.__main__ import main
from rn.resume_intake.config import load_config
from rn.resume_intake.pipeline import ScanSummary, history_cutoff, scan_once
from rn.resume_intake.state import ScanStateError


START = datetime.fromisoformat("2026-03-31T10:15:00+08:00")
CUTOFF = "2026-02-28T02:15:00+00:00"


class MockMailbox:
    def __init__(self, monkeypatch):
        self.messages = {}
        self.uidnext = 1
        self.announce_uidnext = True
        self.uidvalidity = 17
        self.on_search = None
        self.fetch_reply = {}
        self.sessions = []
        factory = Mock(side_effect=self._session)
        monkeypatch.setattr(mail_client, "BoundedImapSSL", factory)
        self.factory = factory

    def add(self, uid, received_at="15-Mar-2026 00:00:00 +0800"):
        self.messages[uid] = received_at
        self.uidnext = max(self.uidnext, uid + 1)

    def _session(self, *args, **kwargs):
        session = Mock()
        session.login.return_value = ("OK", [b"authenticated"])
        session.select.return_value = ("OK", [str(len(self.messages)).encode()])
        responses = {"UIDVALIDITY": self.uidvalidity}
        if self.announce_uidnext:
            responses["UIDNEXT"] = self.uidnext
        session.response.side_effect = lambda code: (
            code, [str(responses[code]).encode()] if code in responses else [None],
        )
        session.uid.side_effect = self._uid
        session.fetch.side_effect = self._sequence_fetch
        self.sessions.append(session)
        return session

    def _uid(self, command, *args):
        if command == "SEARCH":
            _, criterion, interval, *filters = args
            assert criterion == "UID"
            start, end = map(int, interval.split(":"))
            if self.on_search:
                reply = self.on_search(start, end)
                if reply is not None:
                    return reply
            matching = sorted(uid for uid in self.messages if start <= uid <= end)
            if filters:
                assert filters[0] == "SINCE"
                since = datetime.strptime(filters[1], "%d-%b-%Y").date()
                matching = [
                    uid for uid in matching
                    if datetime.strptime(self.messages[uid].strip(), "%d-%b-%Y %H:%M:%S %z").date() >= since
                ]
            return "OK", [" ".join(map(str, matching)).encode()]
        assert command == "FETCH"
        uid, projection = args
        assert projection == "(UID INTERNALDATE)"
        if "," in uid:
            result = []
            for item in uid.split(","):
                value = int(item)
                if value in self.messages:
                    result.append(f'1 (INTERNALDATE "{self.messages[value]}" UID {value})'.encode())
            return "OK", result or [None]
        uid = int(uid)
        if uid in self.fetch_reply:
            return self.fetch_reply[uid]
        if uid not in self.messages:
            return "OK", [None]
        return "OK", [f'1 (INTERNALDATE "{self.messages[uid]}" UID {uid})'.encode()]

    def _sequence_fetch(self, sequence, projection):
        assert projection == "(UID)"
        uids = sorted(self.messages)
        return "OK", [f"{sequence} (UID {uids[int(sequence) - 1]})".encode()]


@pytest.fixture
def mailbox(monkeypatch):
    return MockMailbox(monkeypatch)


@pytest.fixture
def scan_env(tmp_path):
    return {
        "MAILBOX_IMAP_HOST": "imap.example.invalid",
        "MAILBOX_USERNAME": "user@example.invalid",
        "MAILBOX_PASSWORD": "test-only",
        "RESUME_INTAKE_ENABLED": "true",
        "RESUME_INTAKE_STATE_DB": str(tmp_path / "intake.sqlite3"),
        "RESUME_INTAKE_STORAGE_DIR": str(tmp_path / "store"),
        "RESUME_INTAKE_LOCK_DIR": str(tmp_path / "locks"),
    }


def _query(config, sql):
    with closing(sqlite3.connect(config.state_db)) as db:
        return db.execute(sql).fetchall()


def _queued(config):
    return _query(config, "SELECT uid, received_at_utc, status FROM mail_message ORDER BY uid")


def _checkpoint(config):
    return _query(config, """
        SELECT initialized_at_utc, cutoff_utc, history_upper_uid, scanned_through
        FROM mailbox_folder JOIN mailbox_epoch USING (mailbox_id, folder, uidvalidity)
    """)[0]


@pytest.mark.parametrize(
    ("started_at", "expected"),
    [
        ("2024-03-31T10:15:00+08:00", "2024-02-29T02:15:00+00:00"),
        ("2026-03-31T10:15:00+08:00", CUTOFF),
        ("2026-01-31T01:15:00+08:00", "2025-12-30T17:15:00+00:00"),
        ("2026-03-30T17:00:00+00:00", "2026-02-27T17:00:00+00:00"),
        ("2026-03-31T10:15:00.125+08:00", CUTOFF),
    ],
)
def test_history_cutoff_uses_local_calendar_month(started_at, expected):
    assert history_cutoff(datetime.fromisoformat(started_at), ZoneInfo("Asia/Shanghai"), 1).isoformat() == expected


def test_scan_applies_exact_internaldate_boundary_after_coarse_search(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.add(1, "28-Feb-2026 10:14:59 +0800")
    mailbox.add(2, "28-Feb-2026 10:15:00 +0800")
    mailbox.add(3, "27-Feb-2026 23:15:01 -0300")
    mailbox.add(4, "26-Feb-2026 09:00:00 +0800")
    mailbox.add(5, " 1-Mar-2026 01:00:00 +0800")

    assert scan_once(config, initialize_history=True, clock=lambda: START) == ScanSummary("history", 5, 3, 0)

    assert _queued(config) == [
        (2, CUTOFF, "pending"),
        (3, "2026-02-28T02:15:01+00:00", "pending"),
        (5, "2026-02-28T17:00:00+00:00", "pending"),
    ]
    assert mailbox.sessions[0].uid.call_args_list == [
        call("SEARCH", None, "UID", "1:5", "SINCE", "27-Feb-2026"),
        call("FETCH", "1", "(UID INTERNALDATE)"),
        call("FETCH", "2", "(UID INTERNALDATE)"),
        call("FETCH", "3", "(UID INTERNALDATE)"),
        call("FETCH", "5", "(UID INTERNALDATE)"),
    ]
    assert _checkpoint(config) == ("2026-03-31T02:15:00+00:00", CUTOFF, 5, 5)
    assert config.state_db.is_file()


@pytest.mark.parametrize("announce_uidnext", [True, False])
def test_mail_arriving_during_first_scan_is_found_in_next_uid_pass(mailbox, scan_env, announce_uidnext):
    config = load_config(scan_env)
    mailbox.announce_uidnext = announce_uidnext
    mailbox.add(501)

    def new_mail_during_first_window(start, end):
        if (start, end) == (1, 500):
            # Appended messages can have an older INTERNALDATE. Only history filters by date.
            mailbox.add(502, "01-Jan-2026 10:15:00 +0800")

    mailbox.on_search = new_mail_during_first_window
    assert scan_once(config, initialize_history=True, clock=lambda: START) == ScanSummary("history", 501, 1, 0)
    assert _queued(config) == [(501, "2026-03-14T16:00:00+00:00", "pending")]
    assert _checkpoint(config)[2:] == (501, 501)

    assert scan_once(config) == ScanSummary("follow_up", 502, 1, 0)
    assert mailbox.sessions[1].uid.call_args_list == [
        call("SEARCH", None, "UID", "1:501", "SINCE", "27-Feb-2026"),
        call("FETCH", "501", "(UID INTERNALDATE)"),
        call("SEARCH", None, "UID", "502:502"), call("FETCH", "502", "(UID INTERNALDATE)"),
    ]
    assert _checkpoint(config)[2:] == (501, 502)
    assert [row[0] for row in _queued(config)] == [501, 502]
    assert scan_once(config) == ScanSummary("follow_up", 502, 0, 0)
    assert mailbox.sessions[2].uid.call_args_list == [
        call("SEARCH", None, "UID", "1:502", "SINCE", "27-Feb-2026"),
        call("FETCH", "501", "(UID INTERNALDATE)"),
    ]
    for session, count in zip(mailbox.sessions, ("1", "2", "2")):
        assert session.fetch.call_args_list == ([] if announce_uidnext else [call(count, "(UID)")])


@pytest.mark.parametrize("announce_uidnext", [True, False])
def test_restart_uses_original_cutoff_upper_uid_and_last_committed_window(mailbox, scan_env, announce_uidnext):
    config = load_config(scan_env)
    mailbox.announce_uidnext = announce_uidnext
    mailbox.add(22)
    mailbox.add(501, "28-Feb-2026 10:15:00 +0800")
    mailbox.add(1003)

    def interruption(start, end):
        if start == 501:
            raise imaplib.IMAP4.abort("disconnect")

    mailbox.on_search = interruption
    with pytest.raises(mail_client.ImapCheckError, match="IMAP_CONNECTION_LOST"):
        scan_once(config, initialize_history=True, clock=lambda: START)
    assert _checkpoint(config) == ("2026-03-31T02:15:00+00:00", CUTOFF, 1003, 500)
    assert [row[0] for row in _queued(config)] == [22]

    mailbox.add(1004, "15-Apr-2026 01:00:00 +0800")
    mailbox.on_search = None
    restarted_config = load_config({**scan_env, "RESUME_INTAKE_INITIAL_LOOKBACK_MONTHS": "3"})
    assert scan_once(restarted_config, clock=lambda: datetime(2026, 6, 1, tzinfo=timezone.utc)) == ScanSummary(
        "history", 1003, 2, 0,
    )
    assert mailbox.sessions[1].uid.call_args_list == [
        call("SEARCH", None, "UID", "1:500", "SINCE", "27-Feb-2026"),
        call("FETCH", "22", "(UID INTERNALDATE)"),
        call("SEARCH", None, "UID", "501:1000", "SINCE", "27-Feb-2026"),
        call("FETCH", "501", "(UID INTERNALDATE)"),
        call("SEARCH", None, "UID", "1001:1003", "SINCE", "27-Feb-2026"),
        call("FETCH", "1003", "(UID INTERNALDATE)"),
    ]
    assert _checkpoint(config) == ("2026-03-31T02:15:00+00:00", CUTOFF, 1003, 1003)
    assert [row[0] for row in _queued(config)] == [22, 501, 1003]
    assert scan_once(restarted_config) == ScanSummary("follow_up", 1004, 1, 0)
    assert [row[0] for row in _queued(config)] == [22, 501, 1003, 1004]
    for session, count in zip(mailbox.sessions, ("3", "4", "4")):
        assert session.fetch.call_args_list == ([] if announce_uidnext else [call(count, "(UID)")])


def test_missing_uidnext_does_not_rewind_when_mailbox_highest_uid_is_deleted(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.announce_uidnext = False
    mailbox.add(17)
    mailbox.add(19)
    assert scan_once(config, initialize_history=True, clock=lambda: START) == ScanSummary("history", 19, 2, 0)

    del mailbox.messages[19]
    assert scan_once(config) == ScanSummary("follow_up", 19, 0, 0)
    mailbox.sessions[-1].fetch.assert_called_once_with("1", "(UID)")
    assert mailbox.sessions[-1].uid.call_args_list == [
        call("SEARCH", None, "UID", "1:17", "SINCE", "27-Feb-2026"),
        call("FETCH", "17", "(UID INTERNALDATE)"),
    ]
    del mailbox.messages[17]
    assert scan_once(config) == ScanSummary("follow_up", 19, 0, 0)
    mailbox.sessions[-1].fetch.assert_not_called()
    assert _checkpoint(config)[2:] == (19, 19)

    mailbox.add(21)
    assert scan_once(config) == ScanSummary("follow_up", 21, 1, 0)
    assert mailbox.sessions[-1].uid.call_args_list == [
        call("SEARCH", None, "UID", "1:19", "SINCE", "27-Feb-2026"),
        call("SEARCH", None, "UID", "20:21"), call("FETCH", "21", "(UID INTERNALDATE)"),
    ]
    assert [row[0] for row in _queued(config)] == [17, 19, 21]


def test_missing_uidnext_resume_keeps_history_ceiling_after_last_message_removed(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.announce_uidnext = False
    for uid in (17, 501, 1003):
        mailbox.add(uid)

    def interrupt_second_window(start, end):
        if start == 501:
            raise imaplib.IMAP4.abort("synthetic disconnect")

    mailbox.on_search = interrupt_second_window
    with pytest.raises(mail_client.ImapTransportError, match="IMAP_CONNECTION_LOST"):
        scan_once(config, initialize_history=True, clock=lambda: START)
    assert _checkpoint(config)[2:] == (1003, 500)

    del mailbox.messages[1003]
    mailbox.on_search = None
    assert scan_once(config) == ScanSummary("history", 1003, 1, 0)
    assert _checkpoint(config)[2:] == (1003, 1003)
    assert [row[0] for row in _queued(config)] == [17, 501]

    mailbox.add(1004)
    assert scan_once(config) == ScanSummary("follow_up", 1004, 1, 0)
    assert [row[0] for row in _queued(config)] == [17, 501, 1004]


def test_missing_uidnext_can_bootstrap_empty_mailbox_then_find_first_mail(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.announce_uidnext = False
    assert scan_once(config, initialize_history=True, clock=lambda: START) == ScanSummary("history", 0, 0, 0)
    mailbox.sessions[-1].fetch.assert_not_called()
    mailbox.sessions[-1].uid.assert_not_called()
    mailbox.add(17)
    assert scan_once(config) == ScanSummary("follow_up", 17, 1, 0)
    assert _checkpoint(config)[2:] == (0, 17)
    assert [row[0] for row in _queued(config)] == [17]


def test_uid_remap_recovery_resumes_committed_window_with_original_boundary(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.announce_uidnext = False
    mailbox.add(9754)
    mailbox.add(9934)
    assert scan_once(config, initialize_history=True, clock=lambda: START).queued == 2
    mailbox.messages = {7881: mailbox.messages[9754], 8061: mailbox.messages[9934]}
    mailbox.add(8100)

    def disconnect(start, end):
        if start == 8001:
            raise imaplib.IMAP4.abort("synthetic recovery disconnect")

    mailbox.on_search = disconnect
    with pytest.raises(mail_client.ImapTransportError, match="IMAP_CONNECTION_LOST"):
        scan_once(config, clock=lambda: START)
    assert _checkpoint(config)[2:] == (8100, 8000)
    assert _query(config, "SELECT reason,finished_at_utc FROM uid_recovery") == [("UID_APPEARED_BELOW_CURSOR", None)]
    assert _query(config, "SELECT uid FROM recovered_mail ORDER BY uid") == [(9754,), (9934,)]
    mailbox.on_search = None
    mailbox.add(8200, "01-Jan-2026 00:00:00 +0800")
    assert scan_once(config, clock=lambda: START) == ScanSummary("recovery", 8100, 2, 0)
    assert _checkpoint(config)[2:] == (8100, 8100)
    assert [r[0] for r in _queued(config)] == [7881, 8061, 8100]
    assert _query(config, "SELECT count(*),outcome FROM uid_recovery") == [(1,"scanned")]
    assert scan_once(config, clock=lambda: START) == ScanSummary("follow_up", 8200, 1, 0)
    assert [r[0] for r in _queued(config)] == [7881,8061,8100,8200]


@pytest.mark.parametrize("change", ["lower_uid", "same_uid_date"])
def test_anomaly_detected_even_when_highest_uid_does_not_decrease(mailbox, scan_env, change):
    config = load_config(scan_env)
    mailbox.add(8000)
    mailbox.add(9000)
    scan_once(config, initialize_history=True, clock=lambda: START)
    if change == "lower_uid":
        mailbox.messages[7000] = mailbox.messages.pop(8000)
        expected = [7000,9000]
        reason = "UID_APPEARED_BELOW_CURSOR"
    else:
        mailbox.messages[8000] = "16-Mar-2026 00:00:00 +0800"
        expected = [8000,9000]
        reason = "UID_INTERNALDATE_CHANGED"
    assert scan_once(config, clock=lambda: START).phase == "recovery"
    assert [r[0] for r in _queued(config)] == expected
    assert _query(config,"SELECT reason,outcome FROM uid_recovery") == [(reason,"scanned")]


def test_failed_window_transaction_rolls_back_both_pending_rows_and_position(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.add(1)
    mailbox.add(2)
    mailbox.on_search = lambda start, end: ("NO", [b"failed"])
    with pytest.raises(mail_client.ImapCheckError, match="IMAP_SEARCH_FAILED"):
        scan_once(config, initialize_history=True, clock=lambda: START)
    assert _checkpoint(config)[2:] == (2, 0)
    assert _queued(config) == []

    mailbox.on_search = None
    with closing(sqlite3.connect(config.state_db)) as db:
        db.execute("""
            CREATE TRIGGER reject_uid BEFORE INSERT ON mail_message WHEN NEW.uid = 2
            BEGIN SELECT RAISE(ABORT, 'simulated failed SQLite write'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated failed SQLite write"):
        scan_once(config)
    assert _checkpoint(config)[2:] == (2, 0)
    assert _queued(config) == []

    with closing(sqlite3.connect(config.state_db)) as db:
        db.execute("DROP TRIGGER reject_uid")
    assert scan_once(config) == ScanSummary("history", 2, 2, 0)
    assert [row[0] for row in _queued(config)] == [1, 2]


def test_missing_metadata_needs_a_successful_search_to_confirm_removal(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.add(1)
    mailbox.fetch_reply[1] = ("OK", [None])
    with pytest.raises(mail_client.ImapCheckError, match="IMAP_MISSING_FETCH_METADATA"):
        scan_once(config, initialize_history=True, clock=lambda: START)
    assert _checkpoint(config)[2:] == (1, 0)

    mailbox.sessions[0].logout.assert_called_once()
    original = mailbox._uid

    def remove_on_fetch(command, *args):
        if command == "FETCH":
            del mailbox.messages[1]
        return original(command, *args)

    mailbox._uid = remove_on_fetch
    assert scan_once(config) == ScanSummary("history", 1, 0, 1)
    assert _checkpoint(config)[2:] == (1, 1)
    assert _queued(config) == []


def test_changed_uidvalidity_preserves_old_checkpoint_and_rescans_from_original_cutoff(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.add(1)
    scan_once(config, initialize_history=True, clock=lambda: START)
    mailbox.uidvalidity = 23
    mailbox.add(2)

    assert scan_once(config) == ScanSummary("history", 2, 2, 0, invalidated=1)
    assert _checkpoint(config) == ("2026-03-31T02:15:00+00:00", CUTOFF, 2, 2)
    assert _query(config, "SELECT uidvalidity, scanned_through FROM mailbox_epoch ORDER BY uidvalidity") == [
        (17, 1), (23, 2),
    ]
    assert _query(config, "SELECT uidvalidity, uid, status FROM mail_message ORDER BY uidvalidity, uid") == [
        (17, 1, "source_missing"), (23, 1, "pending"), (23, 2, "pending"),
    ]
    mailbox.sessions[1].uid.assert_any_call("SEARCH", None, "UID", "1:2", "SINCE", "27-Feb-2026")

    mailbox.uidvalidity = 17
    with pytest.raises(ScanStateError, match="INTAKE_UIDVALIDITY_REUSED"):
        scan_once(config)
    assert _query(config, "SELECT uidvalidity FROM mailbox_folder") == [(23,)]


def test_invalid_metadata_uid_does_not_commit_window(mailbox, scan_env):
    config = load_config(scan_env)
    mailbox.add(1)
    mailbox.fetch_reply[1] = ("OK", [b'1 (UID 2 INTERNALDATE "15-Mar-2026 00:00:00 +0800")'])

    with pytest.raises(mail_client.ImapCheckError, match="IMAP_INVALID_FETCH_METADATA"):
        scan_once(config, initialize_history=True, clock=lambda: START)
    assert _checkpoint(config)[2:] == (1, 0)
    assert _queued(config) == []


def test_cli_requires_enabled_and_explicit_initialization_before_access(mailbox, scan_env, monkeypatch, capsys):
    from rn.resume_intake.scheduler import run_worker
    monkeypatch.setattr("rn.resume_intake.__main__.run_worker", run_worker)
    for name, value in scan_env.items():
        monkeypatch.setenv(name, value)
    assert main(["--once"]) == 1
    assert capsys.readouterr().err == "INTAKE_HISTORY_NOT_INITIALIZED\n"

    monkeypatch.setenv("RESUME_INTAKE_ENABLED", "false")
    assert main(["--once", "--initialize-history"]) == 2
    assert capsys.readouterr().err == "RESUME_INTAKE_DISABLED\n"
    mailbox.factory.assert_not_called()

    monkeypatch.setenv("RESUME_INTAKE_ENABLED", "true")
    assert main(["--once", "--initialize-history"]) == 0
    assert capsys.readouterr().out == (
        "IMAP_SCAN_OK phase=history scanned_through=0 queued=0 disappeared=0 invalidated=0"
        " complete=0 skipped=0 retry=0 source_missing=0\n"
    )
    mailbox.sessions[0].uid.assert_not_called()
