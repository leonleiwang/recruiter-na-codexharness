"""Short MySQL claims. All external work happens after commit and before fenced writes."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
import random
import re
import secrets
import threading

import pymysql

from .db.facts import ReviewRequired, canonical
from .db.states import FailureKind
from .db.store import one
from .storage import BlobStorageError, store_attachment, verified_bytes

LEASE = 300
MAX_TASK = 1800
HEARTBEAT = 30
QUEUES = {
    "scan": ("mailbox_uid_scan", "scan_status", "PROBING"),
    "mail": ("mail_receive_log", "fetch_status", "FETCHING"),
    "file": ("mail_attachments", "process_status", "PROCESSING"),
    "folder": ("mailbox_sync_state", "sync_status", "RUNNING"),
    "reparse": ("mail_attachments", "checkpoint_meta->>'$.reparse.status'", "RUNNING"),
}
STAGES = ("CLASSIFICATION", "TEXT_EXTRACTION", "STRUCTURED_EXTRACTION", "VALIDATION", "PERSISTENCE")
LIMITS = dict(zip(STAGES, (2, 2, 3, 2, 5)))
CLEAR = "lease_token=NULL,lease_expires_at=NULL,worker_id=NULL"
LIVE = ("lease_token=%s AND lease_expires_at>UTC_TIMESTAMP(6) "
        f"AND processing_started_at>UTC_TIMESTAMP(6)-INTERVAL {MAX_TASK} SECOND")


class LostLease(RuntimeError):
    pass


@dataclass(frozen=True)
class Lease:
    kind: str
    id: int
    token: str

    def guard(self, cur):
        table, field, active = QUEUES[self.kind]
        row = one(cur, f"SELECT * FROM {table} WHERE id=%s AND {field}=%s AND {LIVE} FOR UPDATE",
                  (self.id, active, self.token))
        if not row:
            raise LostLease(self.kind)
        return row

    def update(self, cur, changes, args=()):
        table, field, active = QUEUES[self.kind]
        cur.execute(f"UPDATE {table} SET {changes} WHERE id=%s AND {field}=%s AND {LIVE}",
                    (*args, self.id, active, self.token))
        if not cur.rowcount:
            # A no-op update within the same microsecond is allowed only while still live.
            self.guard(cur)

    def renew(self, store):
        store._run(lambda cur: self.update(cur,
            f"lease_expires_at=LEAST(UTC_TIMESTAMP(6)+INTERVAL {LEASE} SECOND,"
            f"processing_started_at+INTERVAL {MAX_TASK} SECOND)"))


@contextmanager
def heartbeat(store, lease, interval=HEARTBEAT):
    stop = threading.Event()
    lost = threading.Event()

    def renew():
        while not stop.wait(interval):
            try:
                lease.renew(store)
            except (LostLease, pymysql.MySQLError, OSError):
                lost.set()
                return

    def check():
        if lost.is_set():
            raise LostLease(lease.kind)

    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield check
    finally:
        stop.set()
        thread.join()


def claim(store, kind, worker, *, folder=None, scope=None):
    table, status, active = QUEUES[kind]
    if kind not in ("file", "mail", "scan") or (kind != "file" and not (folder and scope)):
        raise ValueError("invalid queue scope")
    clause = ""
    params = ()
    if kind != "file":
        clause = "mailbox_id=%s AND folder=%s AND uid_validity=%s AND "
        params = scope
    ready = "('COLLECTED','PENDING')" if kind == "file" else "('PENDING')"

    def take(cur):
        if folder:
            folder.guard(cur)
        row = one(cur, f"SELECT * FROM {table} WHERE {clause}("
                  f"(({status} IN {ready} OR ({status}='FAILED' AND failure_kind IN ('TRANSIENT','DEPENDENCY'))) "
                  "AND next_retry_at<=UTC_TIMESTAMP(6)) OR "
                  f"({status}=%s AND lease_expires_at<=UTC_TIMESTAMP(6))) ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
                  (*params, active))
        if not row:
            return None
        task = Lease(kind, row["id"], secrets.token_hex(32))
        # A crash after external dispatch cannot safely be treated as a fresh request.
        if kind == "file" and row[status] == active and row["failure_kind"] == "REMOTE_UNKNOWN":
            cur.execute(f"UPDATE mail_attachments SET process_status='REVIEW_REQUIRED',{CLEAR},"
                        "next_retry_at=NULL,last_error_code='INTERRUPTED_DISPATCH' WHERE id=%s", (row["id"],))
            return False
        retry = row[status] == active or (row[status] == "FAILED" and row["failure_kind"] == "TRANSIENT")
        inc = int(retry)
        if kind == "file":
            exhausted = row["retry_count"] >= 10 or row["stage_retry_count"] >= LIMITS[row["process_stage"]]
        else:
            exhausted = row["retry_count"] >= 5
        if retry and exhausted:
            cur.execute(f"UPDATE {table} SET {status}='FAILED',next_retry_at=NULL,{CLEAR},"
                        "failure_kind='PERMANENT',last_error_code='RETRIES_EXHAUSTED' WHERE id=%s", (row["id"],))
            return False
        stage = f"stage_retry_count=stage_retry_count+{inc}," if kind == "file" else ""
        cur.execute(f"UPDATE {table} SET {stage} retry_count=retry_count+%s,{status}=%s,worker_id=%s,"
                    f"lease_token=%s,lease_expires_at=UTC_TIMESTAMP(6)+INTERVAL {LEASE} SECOND,"
                    "processing_started_at=UTC_TIMESTAMP(6),next_retry_at=NULL WHERE id=%s",
                    (inc, active, worker, task.token, task.id))
        return task
    while (result := store._run(take)) is False:
        continue
    return result


def fail(store, lease, kind, code, *, folder=None):
    kind = FailureKind(kind).value
    if not re.fullmatch("[A-Z0-9_]{1,64}", code):
        raise ValueError("safe failure code required")
    _, status, _ = QUEUES[lease.kind]

    def write(cur):
        if folder:
            folder.guard(cur)
        row = lease.guard(cur)
        retries = row.get("stage_retry_count", row["retry_count"])
        limit = LIMITS[row["process_stage"]] if lease.kind == "file" else 5
        delay = None
        if kind == "TRANSIENT" and retries < limit and row["retry_count"] < 10:
            delay = min(960, 60 * 2**retries + random.randint(0, 15))
        elif kind == "DEPENDENCY":
            delay = 60
        state = "REVIEW_REQUIRED" if lease.kind == "file" and kind in ("AMBIGUOUS", "REMOTE_UNKNOWN") else "FAILED"
        lease.update(cur, f"{status}=%s,failure_kind=%s,last_error_code=%s,{CLEAR},"
                     "next_retry_at=TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6))", (state, kind, code, delay))
    store._run(write)


def checkpoint(store, lease, stage, payload, config_version, schema_version, *, exclude=False):
    """Publish a completed stage. T3 alone may mark the primary file completed."""
    if lease.kind != "file" or stage not in STAGES[:-1] or (exclude and stage != "CLASSIFICATION"):
        raise ValueError("invalid checkpoint")
    row = store._run(lease.guard)
    if row["process_stage"] != stage:
        raise LostLease("stage advanced")
    blob = store_attachment(store.artifacts.root, payload, group="steps")
    meta = json.loads(row["checkpoint_meta"] or "{}")
    meta[stage] = dict(source=row["file_sha256"], stage=stage, config=config_version,
                       schema=schema_version, key=blob.relative_path.as_posix(), sha256=blob.sha256)
    next_stage = STAGES[STAGES.index(stage)+1]
    key_field = {"TEXT_EXTRACTION": "extracted_text_key", "STRUCTURED_EXTRACTION": "structured_result_key"}.get(stage)
    assign = f"{key_field}=%s," if key_field else ""
    args = [blob.relative_path.as_posix()] if key_field else []
    def publish(cur):
        current = lease.guard(cur)
        if current["process_stage"] != stage or current["file_sha256"] != row["file_sha256"]:
            raise LostLease("stale checkpoint")
        lease.update(cur, f"{assign} checkpoint_meta=%s,process_stage=%s,stage_retry_count=0,"
                     f"failure_kind=NULL,last_error_code=NULL,process_status=%s,{CLEAR},"
                     "next_retry_at=IF(%s,NULL,UTC_TIMESTAMP(6))",
                     (*args, canonical(meta), "DONE" if exclude else next_stage,
                      "EXCLUDED" if exclude else "PENDING", exclude))
    store._run(publish)


def resume_stage(store, lease, config_version, schema_version):
    row = store._run(lease.guard)
    meta = json.loads(row["checkpoint_meta"] or "{}")
    for i, stage in enumerate(STAGES[:STAGES.index(row["process_stage"])]):
        item = meta.get(stage) or {}
        if (item.get("stage"), item.get("source"), item.get("config"), item.get("schema")) == (
                stage, row["file_sha256"], config_version, schema_version):
            try:
                verified_bytes(store.artifacts.root, "steps", item["key"], item["sha256"])
                continue
            except (KeyError, OSError, BlobStorageError):
                pass
        for invalid in STAGES[i:]:
            meta.pop(invalid, None)
        store._run(lambda cur: lease.update(cur, "checkpoint_meta=%s,process_stage=%s,stage_retry_count=0,"
                   "extracted_text_key=IF(%s,NULL,extracted_text_key),"
                   "structured_result_key=IF(%s,NULL,structured_result_key)", (canonical(meta), stage, i<=1, i<=2)))
        return stage
    return row["process_stage"]


class StageFailure(Exception):
    def __init__(self, kind, code):
        self.kind = kind
        self.code = code
        super().__init__(code)


def work_once(store, worker, handlers, config_version, schema_version, *, limits=None):
    """Injected handlers run outside transactions. Persistence returns T3 arguments."""
    if set(handlers) != set(STAGES):
        raise ValueError("all stage handlers required")
    lease = claim(store, "file", worker)
    if not lease:
        return False
    stage = None
    try:
        with heartbeat(store, lease) as check:
            stage = resume_stage(store, lease, config_version, schema_version)
            row = store._run(lease.guard)
            if row["storage_status"] != "AVAILABLE":
                raise StageFailure("PERMANENT", "SOURCE_UNAVAILABLE")
            source = verified_bytes(store.artifacts.root, "blobs", row["storage_key"], row["file_sha256"], row["file_size"])
            check()
            with (limits or {}).get(stage, nullcontext()):
                check()
                if stage == "STRUCTURED_EXTRACTION":
                    store._run(lambda cur: lease.update(cur, "failure_kind='REMOTE_UNKNOWN',"
                                                       "last_error_code='DISPATCH_STARTED'"))
                else:
                    store._run(lease.guard)
                result = handlers[stage](row, source)
                check()
        if stage == "PERSISTENCE":
            store.complete(row["application_id"], row["id"], lease.token, result)
        else:
            checkpoint(store, lease, stage, result or b"", config_version, schema_version,
                       exclude=stage == "CLASSIFICATION" and result is None)
    except StageFailure as exc:
        fail(store, lease, exc.kind, exc.code)
        if exc.kind == "DEPENDENCY":
            raise
    except ReviewRequired as exc:
        code = str(exc)
        fail(store, lease, "AMBIGUOUS", code if re.fullmatch("[A-Z0-9_]{1,64}", code) else "BUSINESS_REVIEW")
    except BlobStorageError:
        fail(store, lease, "PERMANENT", "ARTIFACT_INVALID")
    except OSError:
        # An uncertain remote response must not be sent again on the next poll.
        if stage == "STRUCTURED_EXTRACTION" or store._run(lease.guard)["failure_kind"] == "REMOTE_UNKNOWN":
            fail(store, lease, "REMOTE_UNKNOWN", "DISPATCH_UNCONFIRMED")
        else:
            fail(store, lease, "DEPENDENCY", "STORAGE_UNAVAILABLE")
            raise StageFailure("DEPENDENCY", "STORAGE_UNAVAILABLE")
    return True


def run_workers(store, handlers, config_version, schema_version, stop, workers=None, reparse=None):
    """Run in a process independent of IMAP. No default parser or external provider."""
    from concurrent.futures import ThreadPoolExecutor

    workers = max(1, int(os.environ.get("RN_INTAKE_WORKERS", "6"))) if workers is None else workers
    text_limit = max(1, int(os.environ.get("RN_INTAKE_TEXT_CONCURRENCY", "6")))
    structured_limit = max(1, int(os.environ.get("RN_INTAKE_STRUCTURED_CONCURRENCY", "6")))
    limits = {
        "TEXT_EXTRACTION": threading.Semaphore(text_limit),
        "STRUCTURED_EXTRACTION": threading.Semaphore(structured_limit),
    }

    def loop(worker):
        while not stop.is_set():
            try:
                processed = work_once(store, worker, handlers, config_version, schema_version, limits=limits)
                if reparse and not stop.is_set():
                    processed = reparse_once(store, worker, reparse) or processed
                if not processed:
                    stop.wait(5)
            except StageFailure:
                stop.wait(60)
            except (LostLease, pymysql.MySQLError):
                stop.wait(5)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(loop, f"intake-{i}") for i in range(workers)]
        for future in futures:
            future.add_done_callback(lambda f: stop.set() if f.exception() else None)
        for future in futures:
            future.result()


def reparse_once(store, worker, parse):
    """Consume only explicit operator requests. Expired invocations require reconciliation."""
    def reserve(cur):
        row = one(cur, "SELECT id,application_id,lease_token FROM mail_attachments WHERE is_primary=1 "
                  "AND process_status='COMPLETED' AND (checkpoint_meta->>'$.reparse.status'='REQUESTED' OR "
                  "(checkpoint_meta->>'$.reparse.status'='RUNNING' AND lease_expires_at<=UTC_TIMESTAMP(6))) "
                  "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED")
        if not row:
            return None
        if row["lease_token"]:
            cur.execute(f"UPDATE mail_attachments SET {CLEAR},last_error_code='INTERRUPTED_REPARSE',"
                        "checkpoint_meta=JSON_SET(checkpoint_meta,'$.reparse.status','REVIEW_REQUIRED') WHERE id=%s",
                        (row["id"],))
            return False
        lease = Lease("reparse", row["id"], secrets.token_hex(32))
        cur.execute("UPDATE mail_attachments SET checkpoint_meta=JSON_SET(checkpoint_meta,'$.reparse.status','RUNNING'),"
                    "worker_id=%s,lease_token=%s,processing_started_at=UTC_TIMESTAMP(6),"
                    f"lease_expires_at=UTC_TIMESTAMP(6)+INTERVAL {LEASE} SECOND WHERE id=%s",
                    (worker, lease.token, lease.id))
        return lease, row["application_id"]

    while (request := store._run(reserve)) is False:
        continue
    if not request:
        return False
    lease, app = request
    try:
        with heartbeat(store, lease) as check:
            ref = store.recorded(app)
            if not ref or ref.attachment_id != str(lease.id):
                raise ReviewRequired("ORIGINAL_MISMATCH")
            source = store.resolve(ref)
            raw = verified_bytes(store.artifacts.root, "blobs", source["storage_key"], ref.file_sha256)
            check()
            data = parse(ref, raw)
            check()
        store.reparse(ref, data, request_token=lease.token)
    except (ReviewRequired, StageFailure, BlobStorageError, OSError):
        store._run(lambda cur: lease.update(cur, f"{CLEAR},last_error_code='REPARSE_REVIEW',"
                   "checkpoint_meta=JSON_SET(checkpoint_meta,'$.reparse.status','REVIEW_REQUIRED')"))
    return True
