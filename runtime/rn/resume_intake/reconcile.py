"""Local reconciliation without original filenames, contact data or model payloads."""
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import json

from .db.snapshot import window
from .db.store import JOIN


def reconcile(store, as_of=None):
    start, end = window(as_of or datetime.now(timezone.utc), 6)
    def read(cur):
        cur.execute("SELECT id,uid_validity,mail_uid,source_channel,rule_version,fetch_status,last_error_code,duplicate_of FROM mail_receive_log ORDER BY id")
        mails = cur.fetchall()
        cur.execute("SELECT id,mail_id,application_id,mime_part_number,attachment_type,classification_reason,"
                    "classification_version,process_stage,process_status,last_error_code FROM mail_attachments ORDER BY id")
        files = cur.fetchall()
        cur.execute("SELECT a.id,a.source_mail_id,a.position_id,p.position_name AS role,a.resume_id,a.status,a.status_reason,"
                    "r.candidate_id,r.parse_revision FROM applications a LEFT JOIN positions p ON p.id=a.position_id "
                    "LEFT JOIN candidate_resume r ON r.id=a.resume_id ORDER BY a.id")
        apps = cur.fetchall()
        cur.execute("WITH eligible AS ("+JOIN+" AND a.submitted_at BETWEEN %s AND %s "
                    "AND EXISTS (SELECT 1 FROM positions p WHERE p.id=a.position_id AND p.status='ACTIVE')), "
                    "ranked AS (SELECT application_id,ROW_NUMBER() OVER(PARTITION BY position_id,candidate_id "
                    "ORDER BY submitted_at DESC,application_id DESC) AS rn FROM eligible) SELECT * FROM ranked",
                    (start,end))
        eligible = {r["application_id"]: r["rn"] for r in cur.fetchall()}
        for app in apps:
            rank = eligible.get(app["id"])
            app["pool_selected"] = rank == 1
            app["pool_reason"] = ("SELECTED" if rank == 1 else "SUPERSEDED" if rank else
                                  "NOT_RECORDED" if app["status"] != "RECORDED" else
                                  "NO_POSITION" if not app["position_id"] else "OUTSIDE_ACTIVE_WINDOW")
        return {"namespace":store.namespace, "mails":mails, "attachments":files, "applications":apps,
                "counts": {"mail":dict(Counter(x["fetch_status"] for x in mails)),
                           "attachment":dict(Counter(x["process_status"] for x in files)),
                           "application":dict(Counter(x["status"] for x in apps))}}
    return store._run(read)


def export(store, path):
    path = Path(path)
    if path.suffix != ".json" or path.resolve() != path.absolute():
        raise ValueError("LOCAL_JSON_PATH_REQUIRED")
    result = reconcile(store)
    with path.open("x", encoding="utf8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    return result["counts"]
