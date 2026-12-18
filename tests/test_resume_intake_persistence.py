import hashlib
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from email.message import EmailMessage
from threading import Event
from unittest.mock import Mock, call

import pytest

from rn.resume_intake import collector, storage
from rn.resume_intake.collector import CollectionSummary, collect_pending
from rn.resume_intake.config import load_config
from rn.resume_intake.mail_client import FolderSnapshot, ImapCheckError
from rn.resume_intake.pipeline import scan_once
from rn.resume_intake.state import IntakeState, ScanStateError


STAMP = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
PDF = b"%PDF-1.7\n%%EOF\n"
SHA256 = hashlib.sha256(PDF).hexdigest()


def _email(message_id, *names, subject="模拟投递"):
    mail = EmailMessage()
    mail["Message-ID"] = message_id
    mail["Subject"] = subject
    mail["From"] = "Synthetic <sender@example.invalid>"
    mail.set_content("This body has no role in attachment intake.")
    for name in names:
        mail.add_attachment(PDF, maintype="application", subtype="octet-stream", filename=name)
    return mail.as_bytes()


@pytest.fixture
def config(tmp_path):
    return load_config({
        "MAILBOX_IMAP_HOST": "example.invalid",
        "MAILBOX_USERNAME": "mock@example.invalid",
        "MAILBOX_PASSWORD": "test-token",
        "RESUME_INTAKE_ENABLED": "true",
        "RESUME_INTAKE_STORAGE_DIR": str(tmp_path / "blobs-root"),
        "RESUME_INTAKE_STATE_DB": str(tmp_path / "state.sqlite3"),
    })


def _scan(config, uidvalidity, uids, *, initialize=False):
    client = Mock()
    client.select_folder.return_value = FolderSnapshot(uidvalidity, max(uids, default=0) + 1)
    client.search_uids.side_effect = lambda start, end, **_: [uid for uid in sorted(uids) if start <= uid <= end]
    client.fetch_received_at.return_value = STAMP
    client.fetch_received_dates.side_effect = lambda epoch, values: {uid: STAMP for uid in values}
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=client)
    factory.return_value.__exit__ = Mock(return_value=False)
    return scan_once(config, initialize_history=initialize, client_factory=factory, clock=lambda: STAMP)


def _collect(config, fetch, *, epoch=17, exists=None):
    return collect_pending(
        config, uidvalidity=epoch, fetch_message=fetch,
        uid_exists=exists if exists is not None else Mock(return_value=True),
        clock=lambda: STAMP,
    )


def _query(config, sql):
    with closing(sqlite3.connect(config.state_db)) as db:
        return db.execute(sql).fetchall()


def _statuses(config):
    return _query(config, "SELECT uidvalidity, uid, status, attempt_count, error_code FROM mail_message ORDER BY 1, 2")


def _files(config):
    return [file for file in config.storage_dir.rglob("*") if file.is_file()]


def test_replay_and_cross_message_dedup_preserve_each_attachment_source(config):
    _scan(config, 17, [1, 2], initialize=True)
    raw = {
        1: _email("<duplicated@example.invalid>", "原简历.pdf", "副本.pdf", "说明.txt"),
        2: _email("<duplicated@example.invalid>", "另一次投递.pdf", subject="第二封邮件"),
    }
    fetch = Mock(side_effect=lambda epoch, uid: raw[uid])

    assert _collect(config, fetch) == CollectionSummary(2, 0, 0, 0)
    assert _scan(config, 17, [1, 2]).queued == 0
    assert _collect(config, fetch) == CollectionSummary(0, 0, 0, 0)
    assert fetch.call_args_list == [call(17, 1), call(17, 2)]
    assert _statuses(config) == [(17, 1, "complete", 1, None), (17, 2, "complete", 1, None)]
    assert _query(config, "SELECT message_id, subject, sender, received_at_utc FROM mail_message ORDER BY uid") == [
        ("<duplicated@example.invalid>", "模拟投递", "Synthetic <sender@example.invalid>", STAMP.isoformat()),
        ("<duplicated@example.invalid>", "第二封邮件", "Synthetic <sender@example.invalid>", STAMP.isoformat()),
    ]
    assert _query(config, """
        SELECT mailbox_id, folder, uidvalidity, uid, part_number, original_filename, sha256, status, reason
        FROM attachment ORDER BY uid, part_number
    """) == [
        ("hr", "INBOX", 17, 1, "2", "原简历.pdf", SHA256, "stored", "ok"),
        ("hr", "INBOX", 17, 1, "3", "副本.pdf", SHA256, "stored", "ok"),
        ("hr", "INBOX", 17, 1, "4", "说明.txt", None, "unsupported", "unsupported_extension"),
        ("hr", "INBOX", 17, 2, "2", "另一次投递.pdf", SHA256, "stored", "ok"),
    ]
    assert _query(config, "SELECT sha256, size_bytes, relative_path FROM blob") == [
        (SHA256, len(PDF), f"blobs/{SHA256[:2]}/{SHA256}"),
    ]
    [file] = _files(config)
    assert file.read_bytes() == PDF


def test_crash_after_publish_before_sqlite_commit_reuses_blob_after_restart(config, monkeypatch):
    _scan(config, 17, [1], initialize=True)
    fetch = Mock(return_value=_email("<first@example.invalid>", "a.pdf"))

    class SimulatedProcessExit(BaseException):
        pass

    def crash_before_commit(*args, **kwargs):
        assert len(_files(config)) == 1
        raise SimulatedProcessExit

    with monkeypatch.context() as patch:
        patch.setattr(IntakeState, "record_result", crash_before_commit)
        with pytest.raises(SimulatedProcessExit):
            _collect(config, fetch)

    [file] = _files(config)
    assert file.read_bytes() == PDF
    assert _statuses(config) == [(17, 1, "pending", 0, None)]
    assert _query(config, "SELECT * FROM attachment") == []
    assert _query(config, "SELECT * FROM blob") == []

    never_replace = Mock(side_effect=AssertionError("A complete, matching blob must be reused"))
    monkeypatch.setattr(storage.os, "replace", never_replace)
    assert _collect(config, fetch) == CollectionSummary(1, 0, 0, 0)
    assert _files(config) == [file]
    assert _query(config, "SELECT uid, sha256 FROM attachment") == [(1, SHA256)]
    assert _statuses(config) == [(17, 1, "complete", 1, None)]
    assert fetch.call_args_list == [call(17, 1), call(17, 1)]


def test_sqlite_failure_rolls_back_blob_record_sources_and_terminal_status(config):
    _scan(config, 17, [1], initialize=True)
    fetch = Mock(return_value=_email("<first@example.invalid>", "a.pdf", "b.pdf"))
    with closing(sqlite3.connect(config.state_db)) as db, db:
        db.execute("""
            CREATE TRIGGER fail_second_attachment BEFORE INSERT ON attachment WHEN NEW.part_number = '3'
            BEGIN SELECT RAISE(ABORT, 'simulated result write failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated result write failure"):
        _collect(config, fetch)
    assert _statuses(config) == [(17, 1, "pending", 0, None)]
    assert _query(config, "SELECT * FROM attachment") == []
    assert _query(config, "SELECT * FROM blob") == []
    assert len(_files(config)) == 1

    with closing(sqlite3.connect(config.state_db)) as db, db:
        db.execute("DROP TRIGGER fail_second_attachment")
    assert _collect(config, fetch) == CollectionSummary(1, 0, 0, 0)
    assert _query(config, "SELECT uid, part_number, sha256 FROM attachment ORDER BY part_number") == [
        (1, "2", SHA256), (1, "3", SHA256),
    ]


def test_storage_failure_keeps_uid_retryable_after_later_message_succeeds(config, monkeypatch):
    _scan(config, 17, [1, 2], initialize=True)
    fetch = Mock(return_value=_email("<same@example.invalid>", "a.pdf"))
    original = collector.store_attachment

    def fail_first_store(root, payload):
        if not _files(config) and fetch.call_count == 1:
            raise OSError("private path")
        return original(root, payload)

    monkeypatch.setattr(collector, "store_attachment", fail_first_store)

    assert _collect(config, fetch) == CollectionSummary(1, 0, 1, 0)
    assert _statuses(config) == [(17, 1, "retry", 1, "ATTACHMENT_STORAGE_FAILED"), (17, 2, "complete", 1, None)]
    monkeypatch.setattr(collector, "store_attachment", original)
    fetch.reset_mock()
    assert _collect(config, fetch) == CollectionSummary(1, 0, 0, 0)
    fetch.assert_called_once_with(17, 1)
    assert _statuses(config) == [(17, 1, "complete", 2, None), (17, 2, "complete", 1, None)]
    assert len(_files(config)) == 1


def test_confirmed_removal_is_distinct_from_failed_fetch_and_partial_response(config):
    _scan(config, 17, [1, 2, 3, 4], initialize=True)
    fetch = Mock(side_effect=[None, None, ImapCheckError("private server text"), None])
    exists = Mock(side_effect=[False, True, OSError("private network details")])

    assert _collect(config, fetch, exists=exists) == CollectionSummary(0, 0, 3, 1)
    assert exists.call_args_list == [call(17, 1), call(17, 2), call(17, 4)]
    assert _statuses(config) == [
        (17, 1, "source_missing", 1, "IMAP_UID_NOT_FOUND"),
        (17, 2, "retry", 1, "MESSAGE_SOURCE_FAILED"),
        (17, 3, "retry", 1, "MESSAGE_SOURCE_FAILED"),
        (17, 4, "retry", 1, "MESSAGE_SOURCE_FAILED"),
    ]


def test_uidvalidity_change_inactivates_old_pending_and_keeps_old_completed_source(config):
    _scan(config, 17, [1, 8], initialize=True)
    fetch = Mock(side_effect=[_email("<old@example.invalid>", "旧投递.pdf"), ImapCheckError("interrupted")])
    assert _collect(config, fetch) == CollectionSummary(1, 0, 1, 0)

    summary = _scan(config, 21, [1])
    assert (summary.scanned_through, summary.queued, summary.invalidated) == (1, 1, 1)
    old_fetch = Mock()
    with pytest.raises(ScanStateError, match="INTAKE_UIDVALIDITY_CHANGED"):
        _collect(config, old_fetch, epoch=17)
    old_fetch.assert_not_called()
    new_fetch = Mock(return_value=_email("<new@example.invalid>", "新投递.pdf"))
    assert _collect(config, new_fetch, epoch=21) == CollectionSummary(1, 0, 0, 0)
    new_fetch.assert_called_once_with(21, 1)
    assert _statuses(config) == [
        (17, 1, "complete", 1, None), (17, 8, "source_missing", 1, "UIDVALIDITY_CHANGED"), (21, 1, "complete", 1, None),
    ]
    assert _query(config, "SELECT uidvalidity, uid, original_filename, sha256 FROM attachment ORDER BY uidvalidity") == [
        (17, 1, "旧投递.pdf", SHA256), (21, 1, "新投递.pdf", SHA256),
    ]
    assert len(_files(config)) == 1


def test_epoch_switch_while_fetch_is_in_flight_rejects_old_content(config):
    _scan(config, 17, [1, 2], initialize=True)

    def rotate_during_fetch(epoch, uid):
        assert (epoch, uid) == (17, 1)
        _scan(config, 21, [1])
        return _email("<old@example.invalid>", "stale.pdf")

    fetch = Mock(side_effect=rotate_during_fetch)
    with pytest.raises(ScanStateError, match="INTAKE_UIDVALIDITY_CHANGED"):
        _collect(config, fetch)
    fetch.assert_called_once_with(17, 1)
    assert _query(config, "SELECT * FROM attachment") == []
    assert _files(config) == []
    assert _statuses(config) == [
        (17, 1, "source_missing", 0, "UIDVALIDITY_CHANGED"),
        (17, 2, "source_missing", 0, "UIDVALIDITY_CHANGED"),
        (21, 1, "pending", 0, None),
    ]


def test_unsupported_attachment_keeps_reason_without_publishing_file(config):
    _scan(config, 17, [1, 2], initialize=True)
    fetch = Mock(side_effect=[_email("<first@example.invalid>", "a.zip"), _email("<second@example.invalid>")])
    assert _collect(config, fetch) == CollectionSummary(0, 2, 0, 0)
    assert _statuses(config) == [
        (17, 1, "skipped", 1, "NO_STORABLE_ATTACHMENTS"), (17, 2, "skipped", 1, "NO_STORABLE_ATTACHMENTS"),
    ]
    assert _query(config, "SELECT uid, status, sha256 FROM attachment") == [(1, "unsupported", None)]
    assert _files(config) == []


def test_upgrades_existing_p102_db_with_pending_rows(config):
    # Recreate the P1-02 table shape without altering its source identity and checkpoint rows.
    _scan(config, 17, [1], initialize=True)
    with closing(sqlite3.connect(config.state_db)) as db:
        db.executescript("""
            DROP TABLE recovered_attachment;
            DROP TABLE recovered_mail;
            DROP TABLE uid_recovery;
            DROP TABLE attachment;
            DROP TABLE blob;
            ALTER TABLE mail_message RENAME TO revised;
            CREATE TABLE mail_message (
                mailbox_id TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity INTEGER NOT NULL,
                uid INTEGER NOT NULL, received_at_utc TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY (mailbox_id, folder, uidvalidity, uid),
                FOREIGN KEY (mailbox_id, folder, uidvalidity)
                    REFERENCES mailbox_epoch (mailbox_id, folder, uidvalidity)
            );
            INSERT INTO mail_message SELECT mailbox_id, folder, uidvalidity, uid, received_at_utc, status FROM revised;
            DROP TABLE revised;
            PRAGMA user_version = 0;
        """)

    assert _collect(config, Mock(return_value=_email("<old@example.invalid>", "待采集.pdf"))) == CollectionSummary(1, 0, 0, 0)
    assert _query(config, "PRAGMA user_version") == [(2,)]
    assert _query(config, "SELECT original_filename FROM attachment") == [("待采集.pdf",)]
    assert _query(config, "SELECT scanned_through FROM mailbox_epoch") == [(1,)]


def test_stop_requested_during_collection_finishes_current_message_only(config):
    _scan(config, 17, [1, 2], initialize=True)
    stop = Event()

    def request_stop(epoch, uid):
        assert (epoch, uid) == (17, 1)
        stop.set()
        return _email("<stop@example.invalid>", "停机前.pdf")

    result = collect_pending(
        config, uidvalidity=17, fetch_message=request_stop,
        uid_exists=Mock(), clock=lambda: STAMP, stop_requested=stop.is_set,
    )
    assert result == CollectionSummary(1, 0, 0, 0)
    assert _statuses(config) == [(17, 1, "complete", 1, None), (17, 2, "pending", 0, None)]
