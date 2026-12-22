"""P2 integration: disposable MySQL and scripted IMAP only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
import json
import os
import threading

import pytest

from test_intake_mysql import server
from test_resume_intake_acceptance import Mailbox, PDF

pytestmark = pytest.mark.skipif(not os.getenv("RN_TEST_MYSQLD"), reason="requires isolated mysqld")
DB = "hr_recruiting_p2"


@pytest.fixture(scope="module")
def database(server):
    from rn.resume_intake.db.migration import migrate
    with server() as db:
        migrate(db, DB, "up")
    return server


@pytest.fixture
def runner(database, monkeypatch, tmp_path):
    from rn.resume_intake import mail_client
    from rn.resume_intake.config import load_config
    from rn.resume_intake.mysql_worker import MailboxRunner
    from rn.resume_intake.db.store import IntakeStore
    with database(DB) as db, db.cursor() as cur:
        for table in ("mail_attachments", "applications", "candidate_resume", "candidates",
                      "mailbox_uid_scan", "mail_receive_log", "mailbox_sync_state"):
            cur.execute("DELETE FROM "+table)
    env = dict(MAILBOX_IMAP_HOST="mock.invalid", MAILBOX_USERNAME="mock", MAILBOX_PASSWORD="synthetic",
               RESUME_INTAKE_STORAGE_DIR=str(tmp_path/"store"), RESUME_INTAKE_ENABLED="true")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    box = Mailbox()
    monkeypatch.setattr(mail_client.BoundedImapSSL, "open", lambda client, *args: box.open(client, *args))
    store = IntakeStore(database, DB, "intake/v1/p2", tmp_path/"store")
    task = MailboxRunner(store, load_config(env))
    task.box = box
    return task


def sql(runner, stmt, *args):
    import pymysql
    with runner.store.connect(DB) as db, db.cursor(pymysql.cursors.DictCursor) as cur:
        cur.execute(stmt, args)
        return cur.fetchall()


def first(runner, table):
    return sql(runner, f"SELECT * FROM {table} ORDER BY id")[0]


def test_mailbox(runner):
    from rn.resume_intake.storage import verified_bytes
    box = runner.box
    box.add(1)
    box.add(2)
    box.messages[2] = box.messages[2].replace(b"service.bosszhipin.com", b"unknown.invalid")
    box.messages[3] = b"Subject: bare\r\n\r\nno attachments"
    assert runner.run(initialize=True) == dict(through=3, downloaded=1, failed=0)
    assert runner.run()["downloaded"] == 0
    assert runner.run(force=False) == {"idle": True}
    scans = sql(runner, "SELECT * FROM mailbox_uid_scan ORDER BY mail_uid")
    assert [r["scan_status"] for r in scans] == ["HANDED_OFF", "CHANNEL_EXCLUDED", "CHANNEL_EXCLUDED"]
    mails = sql(runner, "SELECT * FROM mail_receive_log")
    assert len(mails) == 1
    for mail in mails:
        assert mail["fetch_status"] == "FETCHED" and mail["body_text"].strip() == "private-body"
        assert verified_bytes(runner.config.storage_dir, "eml", mail["eml_storage_key"],
                              mail["eml_sha256"]) == box.messages[mail["mail_uid"]]
    files = sql(runner, "SELECT * FROM mail_attachments")
    assert len(files) == 1
    assert len(list(runner.config.storage_dir.glob("blobs/*/*"))) == 1
    assert not any(box.seen.values())


def test_interrupt(runner, monkeypatch):
    from rn.resume_intake import mysql_worker
    from rn.resume_intake.mail_client import ImapTransportError
    runner.box.announce_uidnext = False
    runner.box.add(1)
    runner.box.add(501)
    original = runner._window
    def interrupt(cur, previous, through, rows, historical):
        original(cur, previous, through, rows, historical)
        if previous:
            raise ImapTransportError("TEST_INTERRUPT")
    monkeypatch.setattr(runner, "_window", interrupt)
    with pytest.raises(ImapTransportError):
        runner.run(initialize=True)
    state = first(runner, "mailbox_sync_state")
    assert state["last_discovered_uid"] == 500 and state["history_upper_uid"] == 501
    assert len(sql(runner, "SELECT id FROM mailbox_uid_scan")) == 1
    monkeypatch.setattr(runner, "_window", original)
    runner.box.add(502)
    assert runner.run()["through"] == 501
    assert runner.run()["through"] == 502
    del runner.box.messages[502]
    assert runner.run()["through"] == 502
    assert first(runner, "mailbox_sync_state")["initial_sync_since"] == state["initial_sync_since"]


def test_claim(runner):
    from rn.resume_intake.queue import claim, LostLease, checkpoint, fail, resume_stage
    runner.box.add(1)
    runner.box.add(2)
    runner.run(initialize=True)
    store = runner.store
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda w: claim(store, "file", w), ("a", "b"))
    assert a.id != b.id and claim(store, "file", "c") is None
    sql(runner, "UPDATE mail_attachments SET lease_expires_at=UTC_TIMESTAMP(6) WHERE id=%s", a.id)
    c = claim(store, "file", "c")
    assert c.id == a.id and c.token != a.token
    for action in (lambda: a.renew(store), lambda: fail(store, a, "TRANSIENT", "OLD"),
                   lambda: checkpoint(store, a, "CLASSIFICATION", b"stale", "1", "1")):
        with pytest.raises(LostLease):
            action()
    c.renew(store)
    checkpoint(store, c, "CLASSIFICATION", b"ok", "1", "1")
    step = claim(store, "file", "step")
    assert resume_stage(store, step, "1", "1") == "TEXT_EXTRACTION"
    checkpoint(store, step, "TEXT_EXTRACTION", b"text", "1", "1")
    next_step = claim(store, "file", "next")
    row = store._run(next_step.guard)
    (store.artifacts.root / row["extracted_text_key"]).write_bytes(b"changed")
    assert resume_stage(store, next_step, "1", "1") == "TEXT_EXTRACTION"
    checkpoint(store, next_step, "TEXT_EXTRACTION", b"text", "1", "1")
    next_step = claim(store, "file", "again")
    assert resume_stage(store, next_step, "1", "1") == "STRUCTURED_EXTRACTION"
    assert resume_stage(store, next_step, "2", "1") == "CLASSIFICATION"
    fail(store, b, "REMOTE_UNKNOWN", "UNCONFIRMED")
    fail(store, next_step, "TRANSIENT", "BUSY")
    assert not claim(store, "file", "wait")
    rows = sql(runner, "SELECT * FROM mail_attachments WHERE id=%s", b.id)
    assert rows[0]["process_status"] == "REVIEW_REQUIRED" and rows[0]["next_retry_at"] is None


def test_mysql_down(runner, monkeypatch):
    import pymysql
    from rn.resume_intake.mysql_worker import serve
    real = runner.store.connect
    runner.box.add(1)
    runner.run(initialize=True)
    runner.box.add(2)
    def down():
        raise pymysql.OperationalError(2003, "synthetic outage")
    monkeypatch.setattr(runner.store, "connect", down)
    class Stop:
        calls = 0
        def is_set(self):
            return self.calls >= 2
        def wait(self, seconds):
            self.calls += 1
            if self.calls == 1:
                assert len(runner.box.sessions) == 1
                monkeypatch.setattr(runner.store, "connect", real)
                assert first(runner, "mailbox_sync_state")["last_discovered_uid"] == 1
                sql(runner, "UPDATE mailbox_sync_state SET next_poll_at=UTC_TIMESTAMP(6)")
    serve(runner, False, False, Stop())
    assert first(runner, "mailbox_sync_state")["last_discovered_uid"] == 2


def test_over_limit(runner):
    runner.box.add(1)
    runner.config = replace(runner.config, max_message_bytes=100)
    assert runner.run(initialize=True)["failed"] == 1
    row = first(runner, "mail_receive_log")
    assert row["last_error_code"] == "MESSAGE_TOO_LARGE" and row["next_retry_at"] is None
    assert not sql(runner, "SELECT * FROM mail_attachments")


def test_uid_isolation(runner, monkeypatch):
    from rn.resume_intake.mysql_worker import SyncError
    from rn.resume_intake.operations import operate
    from test_resume_intake_acceptance import Wire
    runner.box.add(2)
    runner.run(initialize=True)
    old = first(runner, "mail_receive_log")
    runner.box.received_at += timedelta(hours=1)
    with pytest.raises(SyncError, match="UID_INTERNALDATE_CHANGED"):
        runner.run()
    state = first(runner, "mailbox_sync_state")
    assert state["sync_status"] == "QUARANTINED"
    with pytest.raises(SyncError, match="QUARANTINED"):
        runner.run(initialize=True)
    assert first(runner, "mail_receive_log") == old
    args = dict(folder_id=state["id"], operator="admin", reason="server-rotated")
    assert not operate(runner.store, "recover", **args)["applied"]
    operate(runner.store, "recover", apply=True, **args)
    with pytest.raises(SyncError, match="UID_INTERNALDATE_CHANGED"):
        runner.run()
    operate(runner.store, "recover", apply=True, **args)
    original = Wire.__dict__["_reply"]
    def changed(self, command):
        return original(self, command).replace(b"UIDVALIDITY 78", b"UIDVALIDITY 79")
    monkeypatch.setattr(Wire, "_reply", changed)
    assert runner.run()["downloaded"] == 1
    assert first(runner, "mail_receive_log") == old
    assert len(sql(runner, "SELECT * FROM mailbox_uid_scan")) == 2
    assert first(runner, "mailbox_sync_state")["uid_validity"] == 79


def test_retry_and_source_loss(runner, monkeypatch):
    from rn.resume_intake.mail_client import ImapClient, ImapCheckError
    from rn.resume_intake.operations import operate
    runner.box.add(4)
    original = ImapClient.fetch_raw
    def fail(*args, **kwargs):
        raise ImapCheckError("SYNTHETIC")
    monkeypatch.setattr(ImapClient, "fetch_raw", fail)
    assert runner.run(initialize=True)["failed"] == 1
    mail = first(runner, "mail_receive_log")
    state = first(runner, "mailbox_sync_state")
    assert mail["failure_kind"] == "TRANSIENT" and mail["next_retry_at"]
    assert runner.run()["downloaded"] == 0
    args = dict(folder_id=state["id"], queue="mail", ids=[mail["id"]])
    with pytest.raises(RuntimeError):
        operate(runner.store, "retry", apply=True, **args)
    operate(runner.store, "retry", apply=True, operator="tester", reason="test", **args)
    monkeypatch.setattr(ImapClient, "fetch_raw", original)
    assert runner.run()["downloaded"] == 1
    assert first(runner, "mail_receive_log")["id"] == mail["id"]
    runner.box.add(5)
    def gone(self, epoch, uid, **kwargs):
        del runner.box.messages[uid]
        return None
    monkeypatch.setattr(ImapClient, "fetch_raw", gone)
    assert runner.run() == dict(through=5, downloaded=0, failed=1)
    assert sql(runner, "SELECT last_error_code FROM mail_receive_log WHERE mail_uid=5")[0]["last_error_code"] == "SOURCE_MISSING"


def test_storage(runner):
    from rn.resume_intake.operations import operate
    from rn.resume_intake.storage import BlobStorageError, store_attachment
    runner.box.add(1)
    runner.box.add(2)
    runner.run(initialize=True)
    f = first(runner, "mail_attachments")
    state = first(runner, "mailbox_sync_state")
    store_attachment(runner.config.storage_dir, b"orphan")
    assert len(operate(runner.store, "verify")["orphan_candidates"]) == 1
    path = runner.config.storage_dir / f["storage_key"]
    path.unlink()
    assert len(operate(runner.store, "verify")["issues"]) == 2
    args = dict(folder_id=state["id"], ids=[f["id"]], reason="file-lost", operator="mock")
    operate(runner.store, "restore", **args)
    assert not path.exists()
    operate(runner.store, "restore", apply=True, **args)
    assert path.read_bytes() == PDF and not operate(runner.store, "verify")["issues"]
    path.write_bytes(b"damaged")
    with pytest.raises(BlobStorageError):
        operate(runner.store, "restore", apply=True, **args)
    assert path.read_bytes() == b"damaged"


def test_cli(runner, monkeypatch, tmp_path, capsys):
    from rn.resume_intake.__main__ import main
    from rn.resume_intake import service
    sentinel = tmp_path/"ding.sqlite"
    sentinel.write_bytes(b"unchanged")
    monkeypatch.setenv("RECRUITER_REQUEST_DB", str(sentinel))
    for key in list(os.environ):
        if key.startswith("RN_INTAKE_"):
            monkeypatch.delenv(key)
    runner.box.add(7)
    assert main(["--once", "--initialize-history"]) == 2
    assert not runner.box.sessions
    monkeypatch.setattr(service, "configured_store", lambda env: runner.store)
    assert main(["--once", "--initialize-history"]) == 0
    assert main(["--ops", "status"]) == 0
    state = first(runner, "mailbox_sync_state")
    args = ["--ops", "pause", "--folder-id", str(state["id"])]
    assert main(args) == 0
    assert first(runner, "mailbox_sync_state") == state
    assert main(args+["--operator","test","--reason","cli","--apply"]) == 0
    assert main(["--once"]) == 1
    assert main(["--ops","resume","--folder-id",str(state["id"]),"--apply","--operator","test","--reason","cli"]) == 0
    assert main(["--sample-uid","7","--sample-dir", str(tmp_path/"sample")]) == 0
    assert len(sql(runner, "SELECT id FROM mail_receive_log")) == 1
    assert sentinel.read_bytes() == b"unchanged" and not list(tmp_path.rglob("*.sqlite3"))
    output = capsys.readouterr()
    assert "private" not in output.out+output.err and "example.invalid" not in output.out+output.err


def test_backfill(runner):
    from rn.resume_intake.operations import operate
    runner.box.add(3)
    runner.run(initialize=True)
    state = first(runner, "mailbox_sync_state")
    runner.box.add(2)
    args = dict(folder_id=state["id"], ids=[2], operator="admin", reason="backfill")
    operate(runner.store, "backfill", apply=True, **args)
    assert runner.run() == {"downloaded":1, "failed":0, "through":3}
    with pytest.raises(RuntimeError, match="HANDED_OFF"):
        operate(runner.store, "backfill", apply=True, **args)


def test_folder_active_and_heartbeat(runner):
    from rn.resume_intake.mysql_worker import SyncError
    from rn.resume_intake.queue import heartbeat, claim, LostLease
    runner.box.add(1)
    def race(uid):
        with pytest.raises(SyncError, match="FOLDER_BUSY"):
            runner.run()
    runner.box.on_body = race
    runner.run(initialize=True)
    lease = claim(runner.store, "file", "worker")
    sql(runner, "UPDATE mail_attachments SET lease_expires_at=UTC_TIMESTAMP(6)+INTERVAL 30 SECOND")
    import time
    with heartbeat(runner.store, lease, interval=0.05) as check:
        for _ in range(30):
            if sql(runner, "SELECT id FROM mail_attachments WHERE lease_expires_at>UTC_TIMESTAMP(6)+INTERVAL 60 SECOND"):
                break
            time.sleep(0.05)
        else:
            pytest.fail("heartbeat did not extend lease")
        sql(runner, "UPDATE mail_attachments SET lease_token='other'")
        for _ in range(30):
            try:
                check()
            except LostLease:
                break
            time.sleep(0.05)
        else:
            pytest.fail("lost heartbeat was not detected")


def test_injected_worker(runner):
    from rn.resume_intake.queue import STAGES, work_once, StageFailure
    runner.box.add(1)
    runner.run(initialize=True)
    def unknown(row, data):
        assert data == PDF
        raise StageFailure("AMBIGUOUS", "UNVERIFIED_SOURCE")
    handlers = {name: unknown for name in STAGES}
    assert work_once(runner.store, "worker", handlers, "test", "1")
    assert not work_once(runner.store, "worker", handlers, "test", "1")
    assert first(runner, "mail_attachments")["process_status"] == "REVIEW_REQUIRED"


def test_stage_budgets(runner):
    from rn.resume_intake.queue import claim, fail
    runner.box.add(1)
    runner.run(initialize=True)
    for attempt in range(3):
        task = claim(runner.store, "file", "a")
        assert runner.store._run(task.guard)["stage_retry_count"] == attempt
        fail(runner.store, task, "TRANSIENT", "READ_TIMEOUT")
        row = first(runner, "mail_attachments")
        assert bool(row["next_retry_at"]) == (attempt < 2)
        if attempt < 2:
            sql(runner, "UPDATE mail_attachments SET next_retry_at=UTC_TIMESTAMP(6)")
    assert claim(runner.store, "file", "a") is None
    sql(runner, "UPDATE mail_attachments SET process_status='PENDING',next_retry_at=UTC_TIMESTAMP(6)")
    task = claim(runner.store, "file", "a")
    sql(runner, "UPDATE mail_attachments SET failure_kind='REMOTE_UNKNOWN',lease_expires_at=UTC_TIMESTAMP(6)")
    assert claim(runner.store, "file", "b") is None
    assert first(runner, "mail_attachments")["process_status"] == "REVIEW_REQUIRED"


def test_mid_window_database_failure(runner, monkeypatch):
    import pymysql
    runner.box.add(1)
    original = runner._window
    def disconnect(cur, *args):
        original(cur, *args)
        raise pymysql.OperationalError(2013, "synthetic disconnect before commit")
    monkeypatch.setattr(runner, "_window", disconnect)
    with pytest.raises(pymysql.OperationalError):
        runner.run(initialize=True)
    assert not sql(runner, "SELECT id FROM mailbox_uid_scan")
    assert first(runner, "mailbox_sync_state")["last_discovered_uid"] == 0
    sql(runner, "UPDATE mailbox_sync_state SET lease_expires_at=UTC_TIMESTAMP(6)")
    monkeypatch.setattr(runner, "_window", original)
    assert runner.run(force=False)["downloaded"] == 1


def test_reparse_requested(runner):
    from rn.resume_intake.queue import STAGES, work_once, reparse_once
    from rn.resume_intake.operations import operate
    from test_intake_mysql import BASE
    runner.box.add(1)
    runner.run(initialize=True)
    store = runner.store
    state = first(runner, "mailbox_sync_state")
    f = first(runner, "mail_attachments")
    sql(runner, "UPDATE mail_receive_log SET source_channel='boss'")
    sql(runner, "UPDATE mail_attachments SET attachment_type='RESUME'")
    app = store.application(f["mail_id"], f["id"], title="synthetic role", evidence={})
    handlers = {stage: (lambda row, raw: b"mock") for stage in STAGES}
    handlers["PERSISTENCE"] = lambda row, raw: BASE
    for _ in STAGES:
        assert work_once(store, "p2", handlers, "mock", "1")
    ref = store.recorded(app)
    assert ref and ref.parse_revision == 1
    args = dict(folder_id=state["id"], ids=[f["id"]], operator="test", reason="new-version", apply=True)
    operate(store, "reparse", **args)
    assert not work_once(store, "p2", handlers, "mock", "1")
    assert reparse_once(store, "review", lambda ref, data: dict(BASE, validated=False))
    assert store.recorded(app) == ref
    operate(store, "reparse", **args)
    assert reparse_once(store, "review", lambda ref, data: dict(BASE, parser_version="2"))
    assert store.recorded(app).parse_revision == 2
    assert not reparse_once(store, "review", None)


def test_skip_locked(runner):
    from rn.resume_intake.queue import claim
    runner.box.add(1)
    runner.box.add(2)
    runner.run(initialize=True)
    with runner.store.connect(DB) as db, db.cursor() as cur:
        db.begin()
        cur.execute("SELECT id FROM mail_attachments ORDER BY id LIMIT 1 FOR UPDATE")
        locked = cur.fetchone()[0]
        other = claim(runner.store, "file", "second")
        assert other is not None and other.id != locked
        db.rollback()
    assert claim(runner.store, "file", "first").id == locked


def test_two_running_workers(runner):
    from rn.resume_intake.queue import STAGES, run_workers
    runner.box.add(1)
    runner.box.add(2)
    runner.run(initialize=True)
    barrier = threading.Barrier(2, timeout=10)
    stop = threading.Event()
    observed = []

    def classify(row, data):
        assert data == PDF
        observed.append((row["id"], row["worker_id"]))
        barrier.wait()
        stop.set()
        return None

    run_workers(runner.store, dict.fromkeys(STAGES, classify), "1", "1", stop)
    assert len(set(r[0] for r in observed)) == len(set(r[1] for r in observed)) == 2
    assert len(sql(runner, "SELECT id FROM mail_attachments WHERE process_status='EXCLUDED'")) == 2


def test_crash_after_publication(runner, monkeypatch):
    import pymysql
    from rn.resume_intake.operations import verify
    runner.box.add(1)
    publish = runner._publish

    def crash(cur, *args):
        publish(cur, *args)
        raise pymysql.OperationalError(2013, "synthetic interruption")

    monkeypatch.setattr(runner, "_publish", crash)
    with pytest.raises(pymysql.OperationalError):
        runner.run(initialize=True)
    assert not sql(runner, "SELECT id FROM mail_attachments")
    assert len(verify(runner.store)["orphan_candidates"]) == 2
    for table in ("mailbox_sync_state", "mail_receive_log"):
        sql(runner, f"UPDATE {table} SET lease_expires_at=UTC_TIMESTAMP(6)")
    monkeypatch.setattr(runner, "_publish", publish)
    assert runner.run()["downloaded"] == 1
    assert len(sql(runner, "SELECT id FROM mail_attachments")) == 1
    assert not verify(runner.store)["orphan_candidates"]


def test_storage_outage_pauses_downloads(runner, monkeypatch):
    from rn.resume_intake import mysql_worker
    runner.box.add(1)
    runner.box.add(2)
    archive = mysql_worker.archive

    def no_space(*args):
        raise OSError("synthetic disk full")

    monkeypatch.setattr(mysql_worker, "archive", no_space)
    with pytest.raises(mysql_worker.SyncError, match="STORAGE_UNAVAILABLE"):
        runner.run(initialize=True)
    rows = sql(runner, "SELECT * FROM mail_receive_log ORDER BY id")
    assert [row["fetch_status"] for row in rows] == ["FAILED", "PENDING"]
    assert rows[0]["failure_kind"] == "DEPENDENCY"
    assert first(runner, "mailbox_sync_state")["sync_status"] == "IDLE"
    assert runner.run(force=False) == {"idle": True}
    monkeypatch.setattr(mysql_worker, "archive", archive)
    sql(runner, "UPDATE mailbox_sync_state SET next_poll_at=UTC_TIMESTAMP(6)")
    sql(runner, "UPDATE mail_receive_log SET next_retry_at=UTC_TIMESTAMP(6)")
    assert runner.run(force=False)["downloaded"] == 2
    assert first(runner, "mail_receive_log")["retry_count"] == 0


def test_header_limit(runner, monkeypatch):
    import imaplib
    from rn.resume_intake.mail_client import ImapClient, ImapTransportError
    runner.box.add(1)

    def too_large(*args, **kwargs):
        raise imaplib.IMAP4.abort("IMAP_LITERAL_LIMIT_EXCEEDED")

    monkeypatch.setattr(ImapClient, "fetch_section", too_large)
    with pytest.raises(ImapTransportError, match="IMAP_CONNECTION_LOST"):
        runner.run(initialize=True)
    assert first(runner, "mailbox_uid_scan")["scan_status"] == "OVERSIZE"
    assert not sql(runner, "SELECT id FROM mail_receive_log")

def test_old_epoch_file_operations(runner, monkeypatch):
    from rn.resume_intake.operations import operate
    from rn.resume_intake.queue import STAGES, work_once
    from test_intake_mysql import BASE
    from test_resume_intake_acceptance import Wire
    runner.box.add(1)
    runner.box.add(2)
    runner.run(initialize=True)
    files = sql(runner, "SELECT * FROM mail_attachments ORDER BY id")
    first_file, failed = files
    sql(runner, "UPDATE mail_receive_log SET source_channel='boss'")
    sql(runner, "UPDATE mail_attachments SET attachment_type='RESUME' WHERE id=%s", first_file["id"])
    app = runner.store.application(first_file["mail_id"], first_file["id"], title="role", evidence={})
    sql(runner, "UPDATE mail_attachments SET process_status='FAILED',failure_kind='PERMANENT',next_retry_at=NULL WHERE id=%s", failed["id"])
    handlers = dict.fromkeys(STAGES, lambda row, raw: b"mock")
    handlers["PERSISTENCE"] = lambda row, raw: BASE
    for _ in STAGES:
        assert work_once(runner.store, "test", handlers, "1", "1")
    assert runner.store.recorded(app)
    original = Wire._reply
    monkeypatch.setattr(Wire, "_reply", lambda self, cmd: original(self, cmd).replace(b"UIDVALIDITY 78", b"UIDVALIDITY 79"))
    runner.run()
    state = first(runner, "mailbox_sync_state")
    assert state["uid_validity"] == 79
    args = dict(folder_id=state["id"], operator="test", reason="old-epoch", apply=True)
    operate(runner.store, "retry", ids=[failed["id"]], **args)
    operate(runner.store, "reparse", ids=[first_file["id"]], **args)
    path = runner.config.storage_dir / first_file["storage_key"]
    path.unlink()
    operate(runner.store, "restore", ids=[first_file["id"]], **args)
    assert path.read_bytes() == PDF
    assert first(runner, "mailbox_sync_state")["next_poll_at"] == state["next_poll_at"]
    with pytest.raises(RuntimeError, match="TARGET_OUTSIDE_FOLDER"):
        operate(runner.store, "retry", queue="mail", ids=[first_file["mail_id"]], **args)


def test_p3_pipeline(runner):
    from rn.resume_intake.processing import Pipeline, SCHEMA
    from rn.resume_intake.recognition import extract
    from rn.resume_intake.queue import work_once, reparse_once
    from rn.resume_intake.db.facts import present, content_hash, ReviewRequired
    runner.box.add(1)
    runner.box.add(2)
    runner.box.add(3)
    runner.box.messages[3] = runner.box.messages[3].replace(b"service.bosszhipin.com", b"mokahr.com")
    runner.run(initialize=True)
    class Model:
        uses_network = False
        calls = 0
        def generate(self, prompt, inputs, schema, **kwargs):
            self.calls += 1
            assert "13900000001" not in inputs["resume_text"]
            assert "测试甲" not in inputs["resume_text"]
            result = {k: None for k in extract.SCALARS}
            result.update({k: [] for k in (*extract.GROUPS, *extract.FACT_LISTS)})
            item = dict.fromkeys(extract.GROUPS["projects"])
            item.update(name="【系统工程】", quote="项目名称：【系统工程】")
            result["projects"] = [item]
            return result
    model = Model()
    def verify(mail, eml):
        return {"title": "检测员", "external_id": "synthetic-1", "gateway": "fixture"} if mail["mail_uid"] == 1 else None
    def text(row, raw):
        return {"complete": True, "text": "姓名：测试甲\n电话：13900000001\n项目名称：【系统工程】"}
    pipe = Pipeline(runner.store, verify_source=verify, model=model, version="mock-1", extractor=text)
    for _ in range(10):
        if not work_once(runner.store, "worker", pipe.handlers, pipe.version, SCHEMA):
            break
    assert model.calls == 1
    assert sql(runner, "SELECT id FROM applications WHERE status='RECORDED'")
    row = first(runner, "candidates")
    assert row["phone"] == "13900000001"
    # Non-BOSS (Moka) message must never enter mail_receive_log.
    assert len(sql(runner, "SELECT id FROM mail_receive_log")) == 2
    assert len(sql(runner, "SELECT id FROM mailbox_uid_scan WHERE scan_status='CHANNEL_EXCLUDED'")) == 1
    assert present("【系统工程】") and not present("[NAME]")
    with pytest.raises(ReviewRequired):
        content_hash("姓名：<NAME>\n项目")
    from rn.resume_intake.operations import operate
    state = first(runner, "mailbox_sync_state")
    f = first(runner, "mail_attachments")
    operate(runner.store, "reparse", folder_id=state["id"], ids=[f["id"]], operator="test", reason="again", apply=True)
    assert reparse_once(runner.store, "test", pipe.reparse)
    assert model.calls == 2
    from rn.resume_intake.reconcile import export
    report = runner.config.storage_dir / "reconcile.json"
    counts = export(runner.store, report)
    assert counts["application"] == {"RECORDED": 1}
    data = json.loads(report.read_text(encoding="utf8"))
    assert data["applications"][0]["pool_selected"]
    assert "13900000001" not in report.read_text(encoding="utf8")

def test_p3_ambiguous_primary_and_bad_quality(runner):
    from rn.resume_intake.processing import Pipeline, SCHEMA
    from rn.resume_intake.queue import work_once
    from rn.resume_intake.recognition import extract
    from email.parser import BytesParser
    runner.box.add(1)
    runner.box.add(2)
    runner.box.add(3)
    msg = BytesParser(policy=policy.default).parsebytes(runner.box.messages[1])
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="second简历.pdf")
    runner.box.messages[1] = msg.as_bytes(policy=policy.SMTP)
    msg = BytesParser(policy=policy.default).parsebytes(runner.box.messages[2])
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="证书.pdf")
    runner.box.messages[2] = msg.as_bytes(policy=policy.SMTP)
    runner.run(initialize=True)
    class Model:
        uses_network = False
        calls = 0
        def generate(self, *args, **kwargs):
            self.calls += 1
            result = dict.fromkeys(extract.SCALARS)
            result.update({k:[] for k in (*extract.GROUPS,*extract.FACT_LISTS)})
            return result
    model = Model()
    pipe = Pipeline(runner.store, verify_source=lambda m,e: {"title":"合成岗位","external_id":str(m["mail_uid"])},
                    model=model, version="test", extractor=lambda r,b: {"complete":r["mail_id"] != 3,"text":"项目经历"})
    while work_once(runner.store, "worker", pipe.handlers, pipe.version, SCHEMA):
        pass
    assert model.calls <= 2
    assert not sql(runner,"SELECT id FROM candidate_resume")
    assert sql(runner,"SELECT id FROM applications WHERE status='REVIEW_REQUIRED'")
    assert sql(runner,"SELECT id FROM mail_attachments WHERE classification_reason='NON_RESUME' AND process_status='EXCLUDED'")

def test_reparse_skips_expired_request(runner):
    from rn.resume_intake.queue import STAGES, work_once, reparse_once
    from rn.resume_intake.operations import operate
    from test_intake_mysql import BASE
    runner.box.add(1)
    runner.box.add(2)
    runner.run(initialize=True)
    sql(runner,"UPDATE mail_receive_log SET source_channel='boss'")
    sql(runner,"UPDATE mail_attachments SET attachment_type='RESUME'")
    rows = sql(runner,"SELECT * FROM mail_attachments ORDER BY id")
    for i,row in enumerate(rows):
        runner.store.application(row["mail_id"], row["id"], title="Role", evidence={})
        handlers = dict.fromkeys(STAGES, lambda row, raw: b"mock")
        handlers["PERSISTENCE"] = lambda row, raw: dict(BASE, raw_text="Synthetic "+str(row["id"]))
        for _ in STAGES:
            assert work_once(runner.store,"test",handlers,"1","1")
    folder = first(runner,"mailbox_sync_state")["id"]
    operate(runner.store,"reparse",folder_id=folder,ids=[r["id"] for r in rows],operator="test",reason="test",apply=True)
    sql(runner,"UPDATE mail_attachments SET checkpoint_meta=JSON_SET(checkpoint_meta,'$.reparse.status','RUNNING'),"
               "lease_token='expired',worker_id='old',lease_expires_at=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE id=%s",rows[0]["id"])
    assert reparse_once(runner.store,"test",lambda ref, raw: dict(BASE, raw_text="Synthetic "+ref.attachment_id, parser_version="2"))
    final = sql(runner,"SELECT checkpoint_meta FROM mail_attachments ORDER BY id")
    assert [json.loads(x["checkpoint_meta"])["reparse"]["status"] for x in final] == ["REVIEW_REQUIRED","COMPLETED"]
