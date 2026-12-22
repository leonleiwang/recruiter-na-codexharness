"""Private maintenance interface. No mail addresses, file names, paths or content in results."""
import hashlib
import json
import re
from email import policy
from email.parser import BytesParser

from .db.facts import canonical
from .db.store import one
from .message import _parts
from .mysql_worker import SyncError
from .queue import CLEAR, QUEUES, STAGES
from .storage import BlobStorageError, location, store_attachment, verified_bytes


def _rows(cur, statement, args=()):
    cur.execute(statement, args)
    return cur.fetchall()


def _list(cur, errors):
    result = {}
    for kind, (table, status, _) in QUEUES.items():
        if errors:
            result[kind] = _rows(cur, f"SELECT id,{status},last_error_code FROM {table} "
                                 "WHERE last_error_code IS NOT NULL ORDER BY id DESC LIMIT 100")
        elif kind == "folder":
            result[kind] = _rows(cur, "SELECT id,sync_status,last_discovered_uid,initial_sync_completed,"
                                 "uid_validity,quarantine_reason FROM mailbox_sync_state")
        else:
            result[kind] = _rows(cur, f"SELECT {status},COUNT(*) AS total FROM {table} GROUP BY {status}")
    return result


def verify(store):
    def references(cur):
        files = _rows(cur, "SELECT id,storage_key,file_sha256,file_size,checkpoint_meta FROM mail_attachments")
        mails = _rows(cur, "SELECT id,eml_storage_key,eml_sha256 FROM mail_receive_log WHERE eml_sha256 IS NOT NULL")
        return files, mails
    files, mails = store._run(references)
    root = store.artifacts.root
    seen = set()
    issues = []
    def check(group, rid, key, sha, size=None):
        try:
            seen.add(key)
            verified_bytes(root, group, key, sha, size)
        except (BlobStorageError, OSError, ValueError, TypeError):
            issues.append({"group": group, "id": rid, "error": "MISSING_OR_CORRUPT"})
    for row in mails:
        check("eml", row["id"], row["eml_storage_key"], row["eml_sha256"])
    for row in files:
        if row["file_sha256"]:
            check("blobs", row["id"], row["storage_key"], row["file_sha256"], row["file_size"])
        meta = json.loads(row["checkpoint_meta"] or "{}")
        for stage in STAGES:
            if stage in meta:
                item = meta[stage]
                check("steps", row["id"], item.get("key"), item.get("sha256"))
    orphans = []
    for group in ("eml", "blobs", "steps"):
        folder = root/group
        if folder.resolve() != folder:
            raise BlobStorageError("STORAGE_REDIRECTED")
        for prefix in folder.glob("*"):
            if prefix.resolve() != prefix or not prefix.is_dir():
                raise BlobStorageError("STORAGE_REDIRECTED")
            for path in prefix.iterdir():
                if path.resolve() != path or not path.is_file():
                    raise BlobStorageError("STORAGE_REDIRECTED")
                key = path.relative_to(root).as_posix()
                if key not in seen:
                    orphans.append({"group": group, "key_digest": hashlib.sha256(key.encode()).hexdigest()})
    return {"issues": issues, "orphan_candidates": orphans, "distinct_references": len(seen)}


def _restore(store, folder_id, ids):
    # Read, verify and republish outside a DB transaction. Never replace differing bytes.
    def load(cur):
        records = []
        for rid in ids:
            item = one(cur, "SELECT f.*,m.eml_storage_key,m.eml_sha256 FROM mail_attachments f "
                       "JOIN mail_receive_log m ON f.mail_id=m.id JOIN mailbox_sync_state s "
                       "ON s.mailbox_id=m.mailbox_id AND s.folder=m.folder WHERE s.id=%s AND f.id=%s",
                       (folder_id, rid))
            if not item or not item["file_sha256"] or item["storage_status"] not in ("AVAILABLE", "MISSING"):
                raise SyncError("NOT_RECOVERABLE")
            records.append(item)
        return records
    root = store.artifacts.root
    for item in store._run(load):
        raw = verified_bytes(root, "eml", item["eml_storage_key"], item["eml_sha256"])
        message = BytesParser(policy=policy.default).parsebytes(raw)
        part = next((p for number, p in _parts(message) if number == item["mime_part_number"]), None)
        data = part.get_payload(decode=True) if part is not None else None
        if not data or len(data) != item["file_size"] or hashlib.sha256(data).hexdigest() != item["file_sha256"]:
            raise SyncError("RECOVERY_MISMATCH")
        if location(root, "blobs", item["file_sha256"]).relative_to(root).as_posix() != item["storage_key"]:
            raise SyncError("RECOVERY_MISMATCH")
        store_attachment(root, data)


def operate(store, action, *, folder_id=None, queue="file", ids=None, operator=None, reason=None, apply=False):
    if action in ("status", "errors"):
        return store._run(lambda cur: _list(cur, action == "errors"))
    if action == "verify":
        return verify(store)
    if not folder_id or action not in {"pause", "resume", "recover", "retry", "reparse", "backfill", "restore"}:
        raise SyncError("FOLDER_ID_REQUIRED")
    ids = sorted(set(ids or []))
    if (action in {"retry", "reparse", "backfill", "restore"}) != bool(ids) or len(ids)>100 or any(i<=0 for i in ids):
        raise SyncError("INVALID_TARGET_RANGE")
    if apply and (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", operator or "")
                  or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", reason or "")):
        raise SyncError("OPERATOR_AND_REASON_CODE_REQUIRED")
    if action in ("restore", "reparse"):
        queue = "file"
    if action == "backfill":
        queue = "scan"
    if queue not in {"scan", "mail", "file"}:
        raise SyncError("INVALID_QUEUE")
    summary = dict(action=action, folder_id=folder_id, queue=queue, ids=ids, applied=apply)
    if action == "restore" and apply:
        operate(store, "restore", folder_id=folder_id, ids=ids)
        _restore(store, folder_id, ids)

    def perform(cur):
        folder = one(cur, "SELECT * FROM mailbox_sync_state WHERE id=%s FOR UPDATE", (folder_id,))
        if not folder:
            raise SyncError("UNKNOWN_FOLDER")
        current = folder["sync_status"]
        transitions = {"pause": ("IDLE", "PAUSED"), "resume": ("PAUSED", "IDLE"),
                       "recover": ("QUARANTINED", "IDLE")}
        expected, target = transitions.get(action, (current, current))
        if expected != current or current == "RUNNING" or (current == "QUARANTINED" and action != "recover"):
            raise SyncError("INVALID_DIRECTORY_STATE")
        scope = (folder["mailbox_id"], folder["folder"], folder["uid_validity"])
        table, status, _ = QUEUES[queue]
        for rid in ids:
            if action == "backfill":
                if rid > folder["last_discovered_uid"]:
                    raise SyncError("OUTSIDE_SCANNED_RANGE")
                old = one(cur, "SELECT * FROM mailbox_uid_scan WHERE mailbox_id=%s AND folder=%s "
                          "AND uid_validity=%s AND mail_uid=%s FOR UPDATE", (*scope, rid))
                if old and old["scan_status"] not in ("NO_ATTACHMENT", "CHANNEL_EXCLUDED", "FAILED", "SOURCE_MISSING", "OVERSIZE"):
                    raise SyncError("ALREADY_HANDED_OFF_OR_BUSY")
                if apply:
                    if old:
                        cur.execute("UPDATE mailbox_uid_scan SET scan_status='PENDING',retry_count=0,"
                                    "next_retry_at=UTC_TIMESTAMP(6),recovery_batch=%s WHERE id=%s", (reason, old["id"]))
                    else:
                        cur.execute("INSERT INTO mailbox_uid_scan(mailbox_id,folder,uid_validity,mail_uid,"
                                    "recovery_batch) VALUES(%s,%s,%s,%s,%s)", (*scope, rid, reason))
                continue
            join = "JOIN mail_receive_log m ON m.id=q.mail_id" if queue == "file" else ""
            source = "m" if join else "q"
            row = one(cur, f"SELECT q.* FROM {table} q {join} WHERE q.id=%s AND {source}.mailbox_id=%s "
                      f"AND {source}.folder=%s" + (" AND q.uid_validity=%s" if queue != "file" else "") +
                      " FOR UPDATE", (rid, *(scope if queue != "file" else scope[:2])))
            if not row:
                raise SyncError("TARGET_OUTSIDE_FOLDER")
            if action == "retry":
                if row[status] != "FAILED" or row["failure_kind"] in ("REMOTE_UNKNOWN", "AMBIGUOUS"):
                    raise SyncError("NOT_RETRYABLE")
                if apply:
                    reset = "stage_retry_count=0," if queue == "file" else ""
                    cur.execute(f"UPDATE {table} SET {status}='PENDING',{reset}retry_count=0,{CLEAR},"
                                "next_retry_at=UTC_TIMESTAMP(6),failure_kind=NULL,last_error_code=NULL WHERE id=%s", (rid,))
            elif action == "reparse":
                previous = json.loads(row["checkpoint_meta"] or "{}").get("reparse", {})
                if previous.get("status") in ("REQUESTED", "RUNNING"):
                    raise SyncError("REPARSE_ALREADY_REQUESTED")
                if row[status] != "COMPLETED" or not row["is_primary"] or row["storage_status"] != "AVAILABLE":
                    raise SyncError("NOT_REPARSABLE")
                if apply:
                    cur.execute("UPDATE mail_attachments SET checkpoint_meta=JSON_SET(COALESCE(checkpoint_meta,"
                                "JSON_OBJECT()),'$.reparse',JSON_OBJECT('requested_at',UTC_TIMESTAMP(6),"
                                "'operator',%s,'reason',%s,'status','REQUESTED')) WHERE id=%s", (operator, reason, rid))
            elif action == "restore":
                if not row["file_sha256"] or row["storage_status"] not in ("AVAILABLE", "MISSING"):
                    raise SyncError("NOT_RECOVERABLE")
                if apply:
                    cur.execute("UPDATE mail_attachments SET storage_status='AVAILABLE' WHERE id=%s", (rid,))
        if apply:
            event = dict(summary, operator=operator, reason=reason, previous=current,
                         epoch=folder["uid_validity"], through=folder["last_discovered_uid"],
                         anomaly=folder["quarantine_reason"])
            poll = action in ("resume", "recover", "backfill") or (action == "retry" and queue != "file")
            cur.execute("UPDATE mailbox_sync_state SET sync_status=%s,next_poll_at=IF(%s,UTC_TIMESTAMP(6),next_poll_at),"
                        "quarantined_at=NULL,quarantine_reason=NULL,recovery_history=JSON_ARRAY_APPEND("
                        "COALESCE(recovery_history,JSON_ARRAY()),'$',JSON_SET(CAST(%s AS JSON),'$.at',UTC_TIMESTAMP(6))) "
                        "WHERE id=%s", (target, poll, canonical(event), folder_id))
        return summary
    return store._run(perform)
