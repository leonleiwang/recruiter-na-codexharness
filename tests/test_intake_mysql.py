"""Integration tests own a new loopback-only mysqld, never an existing MySQL service."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import Barrier
import time

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RN_TEST_MYSQLD"), reason="set RN_TEST_MYSQLD to a local mysqld binary")
DB = "hr_recruiting_test_v1"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    import pymysql

    root = tmp_path_factory.mktemp("mysql")
    binary = Path(os.environ["RN_TEST_MYSQLD"]).resolve(strict=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    password = secrets.token_hex(32)
    init = root / "init.sql"
    init.write_text(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{password}';\n", encoding="ascii")
    # Avoid non-ASCII Windows argv truncation in mysqld's startup code.
    base = binary.parent.parent
    if os.name == "nt" and base.drive == root.drive:
        basedir, datadir, initfile = ".", os.path.relpath(root / "data", base), "../init.sql"
    else:
        basedir, datadir, initfile = base, root / "data", init
    args = [binary.name, "--no-defaults", f"--basedir={basedir}", f"--datadir={datadir}",
            "--secure-file-priv=NULL", "--mysqlx=OFF", "--skip-log-bin", "--console",
            "--innodb-buffer-pool-size=32M", "--performance-schema=OFF"]
    subprocess.run([*args, "--initialize-insecure"], executable=binary, check=True, cwd=base, timeout=90)
    proc = subprocess.Popen([*args, "--bind-address=127.0.0.1", f"--port={port}", f"--init-file={initfile}"],
                            executable=binary, cwd=base)
    def connect(database=None):
        return pymysql.connect(host="127.0.0.1", port=port, user="root", password=password,
                               database=database, autocommit=True, connect_timeout=2)
    try:
        for _ in range(300):
            if proc.poll() is not None:
                pytest.fail("mysqld stopped during startup")
            try:
                conn = connect()
            except pymysql.err.OperationalError as exc:
                if exc.args[0] != 2003:
                    raise
                time.sleep(.1)
            else:
                conn.close()
                break
        else:
            pytest.fail("mysqld start timeout")
        init.unlink()
        yield connect
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SHUTDOWN")
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=15)
        init.unlink(missing_ok=True)


def test_migration(server):
    import pymysql
    from rn.resume_intake.db.migration import check_database, migrate
    db = "hr_recruiting_rehearsal"
    check_database("hr_recruiting")
    check_database("recruiterdev")
    with server() as conn, conn.cursor() as cur:
        with pytest.raises(ValueError):
            migrate(conn, "piclaw", "up")
        with pytest.raises(ValueError):
            migrate(conn, "rn_intake_old", "up")
        migrate(conn, db, "up")
        with pytest.raises(pymysql.MySQLError):
            migrate(conn, db, "up")
        cur.execute("SELECT VERSION(), @@default_storage_engine")
        print(cur.fetchone())
        cur.execute("SELECT constraint_type,COUNT(*) FROM information_schema.table_constraints "
                    "WHERE constraint_schema=%s GROUP BY constraint_type", (db,))
        counts = dict(cur.fetchall())
        print(counts)
        assert counts == {"PRIMARY KEY": 8, "FOREIGN KEY": 7, "UNIQUE": 9, "CHECK": 43}
        cur.execute("SELECT COUNT(*) FROM information_schema.columns WHERE table_schema=%s", (db,))
        assert cur.fetchone() == (210,)
        cur.execute("SELECT COUNT(*) FROM (SELECT table_name,index_name FROM information_schema.statistics "
                    "WHERE table_schema=%s AND non_unique=1 GROUP BY table_name,index_name) i", (db,))
        assert cur.fetchone() == (21,)
        with pytest.raises(pymysql.MySQLError):
            cur.execute("INSERT INTO positions(position_name,normalized_name,aliases,status) VALUES ('A','a','[]','active')")
        cur.execute("SELECT id FROM mail_attachments FOR UPDATE SKIP LOCKED")
        migrate(conn, db, "down")
        cur.execute("SHOW DATABASES LIKE %s", (db,))
        assert not cur.fetchone()
        migrate(conn, db, "up")
        cur.execute("INSERT INTO positions(position_name,normalized_name,aliases) VALUES ('A','a','[]')")
        with pytest.raises(ValueError, match="nonempty"):
            migrate(conn, db, "down")


NOW = datetime(2024, 8, 31, 4, tzinfo=timezone.utc)
POLICY = "a" * 64
BASE = dict(raw_text="Synthetic profile", name="Example", phone="13800000001", email="test@example.invalid",
            complete=True, validated=True, proj_exp_objs=[{"name": "Sample project"}],
            parser_engine="mock", parser_version="1", schema_version="1")


@pytest.fixture(scope="module")
def store(server, tmp_path_factory):
    from rn.resume_intake.db.migration import migrate
    from rn.resume_intake.db.store import IntakeStore
    with server() as conn:
        migrate(conn, DB, "up")
    return IntakeStore(server, DB, "intake/v1/isolated", tmp_path_factory.mktemp("artifacts"))


def mail(server, instant=NOW, fmt="pdf", account="account"):
    uid = secrets.randbelow(2**32-1)+1
    token = secrets.token_hex(32)
    with server(DB) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO mail_receive_log (mailbox_id, folder, uid_validity, mail_uid,receive_time,"
                    "source_channel,attachment_count,fetch_status,eml_storage_key,eml_sha256,eml_storage_status,"
                    "fetched_at) VALUES (%s,'INBOX',1,%s,%s,'boss',1,'FETCHED','eml',%s,'AVAILABLE',UTC_TIMESTAMP(6))",
                    (account, uid, instant.astimezone(timezone.utc).replace(tzinfo=None), secrets.token_hex(32)))
        mid = cur.lastrowid
        cur.execute("INSERT INTO mail_attachments (mail_id,mime_part_number,original_filename,attachment_type,"
                    "storage_key,file_sha256,file_size,storage_status,process_status,process_stage,worker_id,"
                    "lease_token,lease_expires_at,processing_started_at) VALUES (%s,'2.1',%s,'RESUME',%s,%s,13,"
                    "'AVAILABLE','PROCESSING','PERSISTENCE','mock',%s,UTC_TIMESTAMP(6)+INTERVAL 300 SECOND,UTC_TIMESTAMP(6))",
                    (mid, "sample."+fmt, "blob/"+token, secrets.token_hex(32), token))
        return mid, cur.lastrowid, token


def pending(store, title, instant=NOW, fmt="pdf", **event):
    mid, aid, token = mail(store.connect, instant, fmt)
    app = store.application(mid, aid, title=title, evidence={"source": "template"}, **event)
    return app, aid, token


def submit(store, title, instant=NOW, fmt="pdf", **changes):
    return store.complete(*pending(store, title, instant, fmt), {**BASE, **changes})


def pool(store, title, **kw):
    key = store.freeze("test", store.position(title), NOW, POLICY, **kw)
    return store.restore("test", key).members


def query(store, sql, *args):
    with store.connect(DB) as db, db.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def test_names(store):
    pid = store.position("急聘：高级工程师", create=True)
    assert store.position("高级工程师") == pid
    other = store.position("工程师", create=True)
    assert other != pid
    store.change_position(pid, title="高级开发工程师", aliases=["高级研发"], active=False)
    assert store.position("高级工程师") == store.position("高级研发") == pid
    with pytest.raises(ValueError, match="TAKEN"):
        store.change_position(other, aliases=["高级研发"])
    ref = submit(store, "高级研发")
    with pytest.raises(ValueError, match="inactive"):
        pool(store, "高级研发")
    store.change_position(pid, active=True)
    assert pool(store, "高级研发") == (ref,)
    unknown = submit(store, None)
    assert unknown.position_id is None
    assert pool(store, "高级研发") == (ref,)
    with pytest.raises(ValueError):
        store.freeze("test", None, NOW, POLICY)


def test_same_text_and_scopes(store):
    first = submit(store, "formats")
    last = submit(store, "formats", fmt="doc", raw_text=" Synthetic   profile\r\n")
    other = submit(store, "second", raw_text="Different 2024")
    assert first.candidate_id == last.candidate_id == other.candidate_id
    assert first.resume_id == last.resume_id != other.resume_id
    assert first.application_id != last.application_id and first.attachment_id != last.attachment_id
    assert pool(store, "formats") == (last,)
    assert pool(store, "second") == (other,)
    assert store.resolve(last)["original_filename"].endswith(".doc")
    assert store.resolve(first)["original_filename"].endswith(".pdf")
    for bad in (first.resume_id, replace(last, namespace="legacy/v0"),
                replace(last, file_sha256=first.file_sha256), replace(last, attachment_id=first.attachment_id)):
        with pytest.raises(ValueError):
            store.resolve(bad)


def test_replay_and_integrity(store):
    import pymysql
    mid, aid, token = mail(store.connect)
    args = dict(title="event", evidence={}, external_id="stable")
    app = store.application(mid, aid, **args)
    assert store.application(mid, aid, **args) == app
    second, another, _ = mail(store.connect)
    assert store.application(second, another, **args) == app
    assert query(store, "SELECT duplicate_of FROM mail_receive_log WHERE id=%s", second)[0][0] == mid
    assert query(store, "SELECT application_id FROM mail_attachments WHERE id=%s", another)[0][0] is None
    third, third_id, _ = mail(store.connect, account="another")
    assert store.application(third, third_id, **args) != app
    with pytest.raises(pymysql.IntegrityError):
        query(store, "UPDATE mail_attachments SET is_primary=1,application_id=%s WHERE id=%s", app, another)
    with pytest.raises(pymysql.IntegrityError):
        query(store, "DELETE FROM mail_receive_log WHERE id=%s", mid)
    with pytest.raises(ValueError, match="INVALID_PRIMARY"):
        store.application(third, aid, title="rollback", evidence={})
    with pytest.raises(ValueError, match="unknown position"):
        store.position("rollback")
    assert store.recorded(app) is None
    ref = store.complete(app, aid, token, BASE)
    assert store.recorded(app) == ref
    with pytest.raises(ValueError, match="STALE_TASK"):
        store.complete(app, aid, token, BASE)
    assert store.recorded(app) == ref


def test_aba_failed_then_retry_and_snapshot(store):
    a = submit(store, "sequence", raw_text="A 2023")
    b = submit(store, "sequence", raw_text="A 2024")
    again = submit(store, "sequence", raw_text="A 2023")
    assert a.resume_id == again.resume_id != b.resume_id
    task = pending(store, "sequence")
    with pytest.raises(ValueError, match="TEXT_ONLY"):
        store.complete(*task, dict(BASE, validated=False))
    key = store.freeze("old", int(a.position_id), NOW, POLICY)
    c = store.complete(*task, dict(BASE, raw_text="C"))
    assert pool(store, "sequence") == (c,)
    assert store.restore("old", key).members == (again,)
    with pytest.raises(ValueError):
        store.restore("new", key)
    with pytest.raises(ValueError):
        store.facts("old", key, c)


def test_month_boundary(store):
    edge = datetime(2024, 2, 29, 4, tzinfo=timezone.utc)
    old = submit(store, "month", edge-timedelta(microseconds=1))
    pending(store, "month")
    assert pool(store, "month") == ()
    assert pool(store, "month", months=None) == (old,)
    assert pool(store, "month", months=7) == (old,)
    hit = submit(store, "month", edge)
    submit(store, "month", NOW+timedelta(microseconds=1))
    assert pool(store, "month") == (hit,)
    assert pool(store, "month", months=None) == (hit,)


def test_reparse(store):
    submit(store, "revision", raw_text="Synthetic profile")
    ref = submit(store, "revision", raw_text="unique revision 1")
    key = store.freeze("frozen", int(ref.position_id), NOW, POLICY)
    for data in (dict(BASE, name="Different"), dict(BASE, raw_text="C", proj_exp_objs=[]),
                 dict(BASE, raw_text="Synthetic profile")):
        with pytest.raises(ValueError):
            store.reparse(ref, data)
    assert store.recorded(ref.application_id) == ref
    changed = store.reparse(ref, dict(BASE, raw_text="unique revision 2"))
    assert changed.parse_revision == 2 and changed.fact_sha256 != ref.fact_sha256
    assert store.facts("frozen", key, ref)["raw_text"] == "unique revision 1"
    with pytest.raises(ValueError, match="STALE"):
        store.resolve(ref)
    assert store.resolve(ref, task_id="frozen", snapshot_key=key) == store.resolve(changed)
    assert pool(store, "revision") == (changed,)
    with pytest.raises(ValueError, match="STALE"):
        store.reparse(ref, BASE)
    assert submit(store, "revision", raw_text="unique revision 2").resume_id == ref.resume_id


def test_identity(store):
    a = submit(store, "identity", NOW-timedelta(days=2), name="A", phone="13900000001",
               email="a@example.invalid", raw_text="a1")
    b = submit(store, "identity", name="A", phone="13900000002", email="b@example.invalid", raw_text="b")
    assert a.candidate_id != b.candidate_id
    new = submit(store, "identity", name="A", phone="+86 13900000003", email="A@example.invalid", raw_text="a2")
    late = submit(store, "identity", NOW-timedelta(days=1), name="A", phone="13900000001",
                  email=None, raw_text="a3")
    assert a.candidate_id == new.candidate_id == late.candidate_id
    assert query(store, "SELECT phone,email FROM candidates WHERE id=%s", a.candidate_id)[0] == (
        "13900000003", "a@example.invalid")
    bad = dict(name="A", phone="13900000003", email="b@example.invalid", raw_text="conflict")
    conflict = submit(store, "identity", **bad)
    assert submit(store, "identity", **bad).candidate_id == conflict.candidate_id
    assert query(store, "SELECT identity_status FROM candidates WHERE id=%s", conflict.candidate_id)[0][0] == "CONFLICT"
    for owner, phone, email in ((a, "13900000003", "a@example.invalid"), (b, "13900000002", "b@example.invalid")):
        normal = submit(store, "identity", name="A", phone=phone, email=email, raw_text="again "+phone)
        assert normal.candidate_id == owner.candidate_id
    anon = submit(store, "identity", name="[NAME]", phone="[PHONE]", email=None)
    assert query(store, "SELECT identity_status FROM candidates WHERE id=%s", anon.candidate_id)[0][0] == "UNVERIFIED"
    assert len(pool(store, "identity")) == 4


def test_unknown_title_replay(store):
    from rn.resume_intake.db.facts import ReviewRequired
    mid, aid, _ = mail(store.connect)
    store.application(mid, aid, title="Original role", evidence={}, external_id="replayed")
    with pytest.raises(ReviewRequired, match="EVENT_POSITION_CONFLICT"):
        store.application(mid, aid, title="Unregistered role", evidence={}, external_id="replayed")
    with pytest.raises(ValueError, match="unknown position"):
        store.position("Unregistered role")


def test_concurrent(store):
    gate = Barrier(4)
    def worker(i):
        gate.wait(timeout=10)
        return submit(store, "parallel", name="Parallel", phone="13700000001", email=None)
    with ThreadPoolExecutor(max_workers=4) as workers:
        refs = list(workers.map(worker, range(4)))
    assert len({r.application_id for r in refs}) == 4
    assert len({r.resume_id for r in refs}) == len({r.candidate_id for r in refs}) == 1
    assert pool(store, "parallel") == (max(refs, key=lambda r: int(r.application_id)),)


def test_lease_and_rollback(store):
    task = pending(store, "stale")
    query(store, "UPDATE mail_attachments SET lease_expires_at=UTC_TIMESTAMP(6) WHERE id=%s", task[1])
    with pytest.raises(ValueError, match="STALE_TASK"):
        store.complete(*task, BASE)
    assert store.recorded(task[0]) is None
    failed = pending(store, "stale")
    import pymysql
    with pytest.raises(pymysql.DataError):
        store.complete(*failed, dict(BASE, phone="13700000002", email=None, degree="a"*600))
    assert not query(store, "SELECT id FROM candidates WHERE phone='13700000002'")
    assert store.recorded(failed[0]) is None
    assert not pool(store, "stale")


def test_restore_duplicate(store, tmp_path):
    import hashlib
    blob = b"mock original"
    sha = hashlib.sha256(blob).hexdigest()
    key = f"blobs/{sha[:2]}/{sha}"
    task = pending(store, "repair", external_id="repair-1")
    query(store, "UPDATE mail_attachments SET file_sha256=%s,storage_key=%s WHERE id=%s", sha, key, task[1])
    ref = store.complete(*task, BASE)
    mid, aid, _ = mail(store.connect)
    store.application(mid, aid, title="repair", evidence={}, external_id="repair-1")
    query(store, "UPDATE mail_attachments SET storage_status='MISSING' WHERE id=%s", task[1])
    with pytest.raises(ValueError, match="UNAVAILABLE"):
        store.resolve(ref)
    path = tmp_path / key
    path.parent.mkdir(parents=True)
    path.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="WRONG_ORIGINAL"):
        store.restore_original(ref, aid, tmp_path, operator="tester")
    path.write_bytes(blob)
    with pytest.raises(ValueError, match="UNVERIFIED"):
        store.restore_original(ref, aid, tmp_path, operator="tester")
    query(store, "UPDATE mail_attachments SET file_sha256=%s,storage_key=%s WHERE id=%s", sha, key, aid)
    store.restore_original(ref, aid, tmp_path, operator="tester")
    assert store.recorded(task[0]) == ref
    assert store.resolve(ref)["storage_key"] == key
    with pytest.raises(ValueError, match="NOT_REPAIRABLE"):
        store.restore_original(ref, aid, tmp_path, operator="tester")


def test_concurrent_replay(store):
    mid, aid, token = mail(store.connect)
    gate = Barrier(2)
    def work(_):
        gate.wait(timeout=10)
        app = store.application(mid, aid, title="race", evidence={})
        gate.wait(timeout=10)
        try:
            return store.complete(app, aid, token, dict(BASE, name="Race", phone=None, email=None))
        except ValueError as exc:
            assert str(exc) == "STALE_TASK"
            return store.recorded(app)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(work, range(2))
    assert first == second and first is not None
    assert pool(store, "race") == (first,)


def test_legacy_source_isolation(store):
    from rn.resume_screening.parsing.resume_mysql import ResumeMySQLBackend
    for forbidden in (DB, "recruiterdev"):
        with pytest.raises(ValueError, match="LEGACY"):
            ResumeMySQLBackend(database=forbidden, password="", user="")._connect()
    with pytest.raises(ValueError, match="legacy"):
        store.resolve("42")


def test_read_only_snapshot_after_disable(store):
    ref = submit(store, "historical")
    pid = int(ref.position_id)
    key = store.freeze("past", pid, NOW, POLICY)
    store.change_position(pid, active=False)
    assert store.restore("past", key).members == (ref,)
    with pytest.raises(ValueError, match="inactive"):
        store.freeze("new", pid, NOW, POLICY)
    path = store.artifacts.root / (key+".json")
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        store.restore("past", key)


def test_reparse_regression(store):
    ref = submit(store, "quality", raw_text="Quality", education_objs=[{"school": "Test"}])
    with pytest.raises(ValueError, match="REGRESSION"):
        store.reparse(ref, dict(BASE, raw_text="Quality"))
    assert store.recorded(ref.application_id) == ref


def test_ambiguous_and_precedence(store):
    mid, _, _ = mail(store.connect)
    app = store.application(mid, None, title="ambiguous", evidence={}, platform_time=NOW-timedelta(days=1))
    assert query(store, "SELECT status,submitted_at_source FROM applications WHERE id=%s", app)[0] == (
        "REVIEW_REQUIRED", "PLATFORM")
    assert not pool(store, "ambiguous")


def test_commit_reply_lost(store, monkeypatch):
    import pymysql
    task = pending(store, "unknown-commit")
    original = pymysql.connections.Connection.commit
    calls = []

    def lost(db):
        original(db)
        calls.append(True)
        if len(calls) == 2:  # source timestamp read, then T3
            raise pymysql.err.OperationalError(2013, "synthetic lost commit reply")

    with monkeypatch.context() as mp:
        mp.setattr(pymysql.connections.Connection, "commit", lost)
        with pytest.raises(pymysql.err.OperationalError):
            store.complete(*task, dict(BASE, name=None, phone=None, email=None))
    assert len(calls) == 2
    ref = store.recorded(task[0])
    assert ref is not None and pool(store, "unknown-commit") == (ref,)


def test_candidate_dates_and_nullable_facts(store):
    jobs = [{"nature": "全职", "start": "2023-01", "end": "2024-08"}]
    ref = submit(store, "dates", raw_text="2023-01 2024-08", job_exp_objs=jobs)
    data = query(store, "SELECT work_year,education_objs,work_year_as_of FROM candidate_resume WHERE id=%s",
                 ref.resume_id)[0]
    assert str(data[0]) == "1.67" and data[1] is None and str(data[2]) == "2024-08-31"
    ambiguous = submit(store, "dates", raw_text="2023-01", job_exp_objs=[{"nature": "全职", "start": "2023-01"}],
                       work_year_reported="2 years")
    assert query(store, "SELECT work_year,work_year_reported FROM candidate_resume WHERE id=%s",
                 ambiguous.resume_id)[0] == (None, "2 years")


def test_scan_keys_and_constraints(store):
    import pymysql
    sql = ("INSERT INTO mailbox_uid_scan(mailbox_id,folder,uid_validity,mail_uid,scan_status) "
           "VALUES ('test','INBOX',%s,1,'NO_ATTACHMENT')")
    query(store, sql, 1)
    query(store, sql, 2)
    with pytest.raises(pymysql.IntegrityError):
        query(store, sql, 1)
    with pytest.raises(pymysql.MySQLError):
        query(store, "UPDATE mailbox_uid_scan SET scan_status='HANDED_OFF' WHERE mailbox_id='test'")
    assert query(store, "SELECT COUNT(*) FROM mail_receive_log WHERE mailbox_id='test'")[0][0] == 0
