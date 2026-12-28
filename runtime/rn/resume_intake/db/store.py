"""P1 data access. Each transaction owns its connection and its named locks."""
from datetime import datetime
import hashlib
from pathlib import Path
import json
import re

import pymysql

from .facts import ARRAYS, JSON_FIELDS, ReviewRequired, canonical, contacts, content_hash, digest, norm, prepare, utc
from .migration import check_database
from .snapshot import Artifacts, Reference, Snapshot, window

HASH_VERSION = "lines/1"
JOIN = """
 SELECT a.position_id,r.candidate_id,a.id AS application_id,r.id AS resume_id,
        f.id AS attachment_id,f.file_sha256,r.parse_revision,r.fact_sha256,
        a.submitted_at,f.storage_key,f.storage_status,f.original_filename
 FROM applications a
 JOIN candidate_resume r ON r.id=a.resume_id
 JOIN mail_attachments f ON f.application_id=a.id AND f.mail_id=a.source_mail_id
    AND f.resume_id=r.id AND f.is_primary=1 AND f.process_status='COMPLETED'
 WHERE a.status='RECORDED' AND r.quality_status='VALID'
"""


# The eligible application range is the leading access path. The generated
# unique key identifies its primary attachment without scanning completed files.
POOL_JOIN = JOIN.replace(" JOIN candidate_resume", " STRAIGHT_JOIN candidate_resume").replace(
    " JOIN mail_attachments f ON f.application_id=a.id AND f.mail_id=a.source_mail_id",
    " STRAIGHT_JOIN mail_attachments f ON f.primary_application_id=a.id AND f.mail_id=a.source_mail_id")


def pool_query(window_start=True):
    sql = POOL_JOIN + " AND a.position_id=%s AND a.submitted_at<=%s"
    if window_start:
        sql += " AND a.submitted_at>=%s"
    return ("WITH eligible AS ("+sql+"), ranked AS (SELECT eligible.*, ROW_NUMBER() OVER ("
            "PARTITION BY position_id,candidate_id ORDER BY submitted_at DESC,application_id DESC) AS rn "
            "FROM eligible) SELECT * FROM ranked WHERE rn=1 ORDER BY submitted_at DESC,application_id DESC")


def one(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()


def insert(cur, table, fields):
    # All identifiers come from fixed projection lists, never from input keys.
    cols = ",".join(fields)
    cur.execute(f"INSERT INTO {table} ({cols}) VALUES ({','.join(['%s']*len(fields))})",
                tuple(fields.values()))
    return cur.lastrowid


def position_key(title):
    # Only strip explicit recruiting adornments. Preserve level, region and role qualifiers.
    key = re.sub(r"^(?:急聘|诚聘)[: ]*", "", norm(title))
    key = re.sub(r"\s*\((?:急聘|诚聘|招聘中)\)$", "", key).strip()
    if not key:
        raise ValueError("empty position")
    return key


class UnknownPosition(ValueError):
    pass


def position(cur, title, *, create):
    key = position_key(title)
    cur.execute("SELECT id FROM positions WHERE normalized_name=%s OR JSON_CONTAINS(aliases,JSON_QUOTE(%s))",
                (key, key))
    hits = cur.fetchall()
    if len(hits) > 1:
        raise ReviewRequired("AMBIGUOUS_POSITION")
    if hits:
        return hits[0]["id"]
    if not create:
        raise UnknownPosition("unknown position")
    return insert(cur, "positions", dict(position_name=title.strip(), normalized_name=key, aliases="[]"))


def identity(cur, facts, observed):
    name, phone, email = contacts(facts)
    matches = set()
    for field, value in (("phone", phone), ("email", email)):
        if value:
            cur.execute(f"SELECT id FROM candidates WHERE {field}=%s UNION "
                        f"SELECT candidate_id FROM candidate_resume WHERE {field}=%s", (value, value))
            matches.update(row["id"] for row in cur.fetchall())
    rows = [one(cur, "SELECT * FROM candidates WHERE id=%s FOR UPDATE", (key,)) for key in sorted(matches)]
    normal = [r for r in rows if r["identity_status"] != "CONFLICT"]
    status = "UNVERIFIED"
    detail = fingerprint = None
    target = None
    if name and (phone or email):
        status = "NORMAL"
        if len(normal) == 1 and normal[0]["name_norm"] == name:
            target = normal[0]
        if (rows and not target) or (target and any(
                value and target[field] and target[field] != value and target[field+"_observed_at"] == observed
                for field, value in (("phone", phone), ("email", email)))):
            status = "CONFLICT"
            detail = canonical({"reason": "inconsistent_contacts", "candidate_ids": [r["id"] for r in normal]})
            fingerprint = digest(canonical([name, phone, email, detail]))
            same = [r for r in rows if r["conflict_fingerprint"] == fingerprint]
            target = same[0] if len(same) == 1 else None
    if target:
        updates = {"first_seen_at": min(observed, target["first_seen_at"]),
                   "last_seen_at": max(observed, target["last_seen_at"])}
        if name and not target.get("name"):
            updates.update({"name": facts["name"], "name_norm": name})
        for field, value in (("phone", phone), ("email", email)):
            stamp = field + "_observed_at"
            if value and (not target[stamp] or observed > target[stamp]):
                updates.update({field: value, stamp: observed})
        assignments = ",".join(k+"=%s" for k in updates)
        cur.execute(f"UPDATE candidates SET {assignments} WHERE id=%s", (*updates.values(), target["id"]))
        return target["id"]
    return insert(cur, "candidates", dict(
        name=facts["name"], name_norm=name, phone=phone, email=email,
        phone_observed_at=observed if phone else None, email_observed_at=observed if email else None,
        first_seen_at=observed, last_seen_at=observed, identity_status=status,
        identity_conflict_detail=detail, conflict_fingerprint=fingerprint))


def versions(cur, candidate_id, sha):
    cur.execute("SELECT id FROM candidate_resume WHERE candidate_id=%s AND "
                "((hash_version=%s AND content_sha256=%s) OR "
                "(current_hash_version=%s AND current_text_sha256=%s)) FOR UPDATE",
                (candidate_id, HASH_VERSION, sha, HASH_VERSION, sha))
    return {row["id"] for row in cur.fetchall()}


def projection(facts, sha, artifact):
    fields = {k: canonical(v) if k in JSON_FIELDS and v is not None else v for k, v in facts.items()}
    return dict(fields, current_hash_version=HASH_VERSION, current_text_sha256=sha,
                artifact_key=artifact+".json", fact_sha256=artifact)


class IntakeStore:
    def __init__(self, connect, database, namespace, artifact_root):
        check_database(database)
        if not re.fullmatch(r"intake/v1/[a-z0-9_-]{1,64}", namespace):
            raise ValueError("intake namespace required")
        self.connect = connect
        self.database = database
        self.namespace = namespace
        self.artifacts = Artifacts(artifact_root)

    def _run(self, action, locks=()):
        for attempt in range(3):
            with self.connect() as db, db.cursor(pymysql.cursors.DictCursor) as cur:
                db.select_db(self.database)
                cur.execute("SET SESSION time_zone='+00:00'")
                cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
                held = []
                try:
                    for key in sorted({digest(self.database + "/" + x) for x in locks}):
                        if one(cur, "SELECT GET_LOCK(%s,10) AS ok", (key,))["ok"] != 1:
                            raise TimeoutError("intake lock")
                        held.append(key)
                    db.begin()
                    result = action(cur)
                except pymysql.MySQLError as exc:
                    db.rollback()
                    if exc.args[0] not in (1205, 1213) or attempt == 2:
                        raise
                except Exception:
                    db.rollback()
                    raise
                else:
                    db.commit()  # Never replay an uncertain commit.
                    return result
                finally:
                    if db.open:
                        for key in reversed(held):
                            cur.execute("SELECT RELEASE_LOCK(%s)", (key,))

    def position(self, title, *, create=False):
        return self._run(lambda cur: position(cur, title, create=create), ["positions"])

    def active_positions(self):
        def query(cur):
            cur.execute(
                "SELECT p.id, p.position_name, p.normalized_name, p.aliases, "
                "(SELECT COUNT(*) FROM applications a WHERE a.position_id=p.id AND a.status='RECORDED') AS app_count "
                "FROM positions p WHERE p.status='ACTIVE' ORDER BY p.id"
            )
            return list(cur.fetchall())
        return self._run(query)

    def list_position_candidates(self, position_id: int, *, months: int | None = 6):
        """Read-only projection of eligible candidates in a position pool (no snapshot created)."""
        from datetime import timezone
        now = datetime.now(timezone.utc)
        start, end = window(now, months)

        def query(cur):
            sql = pool_query(window_start=start is not None)
            params = (position_id, end, start) if start is not None else (position_id, end)
            cur.execute(sql, params)
            return list(cur.fetchall())

        rows = self._run(query)
        out = []
        for row in rows:
            try:
                facts = self.artifacts.read(row["fact_sha256"])
            except Exception:
                continue
            out.append({
                "candidate_id": f"INTAKE-{self.namespace.rsplit('/', 1)[-1]}-{row['candidate_id']}",
                "resume_id": str(row["resume_id"]),
                "application_id": str(row["application_id"]),
                "position_id": str(row["position_id"]),
                "submitted_at": str(row["submitted_at"] or ""),
                "name": facts.get("name"),
                "degree": facts.get("degree"),
                "total_work_years": float(facts["work_year"]) if facts.get("work_year") is not None else None,
                "location": facts.get("current_city") or facts.get("expected_city"),
                "current_position": facts.get("work_position"),
                "work_experiences": list(facts.get("job_exp_objs") or []),
                "skills": [
                    r.get("skill_name") or r.get("name") or r.get("value")
                    for r in (facts.get("skills_objs") or [])
                    if isinstance(r, dict) and (r.get("skill_name") or r.get("name") or r.get("value"))
                ],
                "raw_text": str(facts.get("raw_text") or ""),
            })
        return out

    def change_position(self, position_id, *, title=None, aliases=(), active=None):
        def change(cur):
            row = one(cur, "SELECT * FROM positions WHERE id=%s FOR UPDATE", (position_id,))
            if not row:
                raise ValueError("unknown position")
            display = row["position_name"] if title is None else title.strip()
            key = position_key(display)
            names = set(json.loads(row["aliases"])) | {row["normalized_name"], key}
            names.update(position_key(alias) for alias in aliases)
            cur.execute("SELECT normalized_name,aliases FROM positions WHERE id<>%s", (position_id,))
            for other in cur.fetchall():
                if names.intersection([other["normalized_name"], *json.loads(other["aliases"])]):
                    raise ReviewRequired("POSITION_NAME_TAKEN")
            status = row["status"] if active is None else ("ACTIVE" if active else "INACTIVE")
            cur.execute("UPDATE positions SET position_name=%s, normalized_name=%s, aliases=%s,status=%s WHERE id=%s",
                        (display, key, canonical(sorted(names-{key})), status, position_id))
        self._run(change, ["positions"])

    def application(self, mail_id, primary_id, *, title, evidence, external_id=None,
                    platform_time=None, event_slot="1", lease=None):
        """T2. Caller supplies only verified platform IDs and the confirmed applied title."""
        def create(cur):
            if lease is not None:
                lease.guard(cur)
            mail = one(cur, "SELECT * FROM mail_receive_log WHERE id=%s FOR UPDATE", (mail_id,))
            if not mail or mail["fetch_status"] != "FETCHED" or not mail["source_channel"]:
                raise ValueError("unverified mail")
            scope = [mail["source_channel"], mail["mailbox_id"]]
            if not event_slot or (external_id is not None and not external_id.strip()):
                raise ValueError("event identity")
            event = ["platform", external_id] if external_id else ["local", str(mail_id), event_slot]
            key = digest(canonical(["event/1", *scope, *event]))
            old = one(cur, "SELECT * FROM applications WHERE event_key=%s FOR UPDATE", (key,))
            if old:
                if title and old["position_id"] is not None:
                    try:
                        reported = position(cur, title, create=False)
                    except UnknownPosition as exc:
                        raise ReviewRequired("EVENT_POSITION_CONFLICT") from exc
                    if reported != old["position_id"]:
                        raise ReviewRequired("EVENT_POSITION_CONFLICT")
                if old["source_mail_id"] != mail_id:
                    if mail["duplicate_of"] not in (None, old["source_mail_id"]):
                        raise ReviewRequired("DUPLICATE_SOURCE_CONFLICT")
                    cur.execute("UPDATE mail_receive_log SET duplicate_of=%s WHERE id=%s",
                                (old["source_mail_id"], mail_id))
                elif primary_id is not None:
                    primary = one(cur, "SELECT id FROM mail_attachments WHERE application_id=%s AND is_primary=1",
                                  (old["id"],))
                    if not primary or primary["id"] != primary_id:
                        raise ReviewRequired("PRIMARY_MISMATCH")
                return old["id"]
            if mail["duplicate_of"]:
                raise ReviewRequired("DUPLICATE_SOURCE_CONFLICT")
            submitted, source = next((value, kind) for value, kind in (
                (utc(platform_time) if platform_time else None, "PLATFORM"), (mail["mail_date"], "MAIL_DATE"),
                (mail["server_received_at"], "MAIL_RECEIVED"), (mail["receive_time"], "COLLECTED")) if value)
            pid = position(cur, title, create=True) if title else None
            app = insert(cur, "applications", dict(
                position_id=pid, source_mail_id=mail_id, source_channel=scope[0], source_account_id=scope[1],
                external_application_id=external_id, event_key=key, event_key_version="event/1",
                event_evidence=canonical(event), applied_position_raw=title, position_evidence=canonical(evidence),
                status="PENDING" if primary_id else "REVIEW_REQUIRED",
                status_reason=None if primary_id else "NO_UNIQUE_PRIMARY",
                submitted_at=submitted, submitted_at_source=source))
            if primary_id:
                cur.execute("UPDATE mail_attachments SET application_id=%s,is_primary=1 WHERE id=%s AND mail_id=%s "
                            "AND attachment_type='RESUME' AND application_id IS NULL AND resume_id IS NULL "
                            "AND process_status NOT IN ('COMPLETED','EXCLUDED','REVIEW_REQUIRED')",
                            (app, primary_id, mail_id))
                if cur.rowcount != 1:
                    raise ReviewRequired("INVALID_PRIMARY")
            if lease is not None:
                lease.guard(cur)
            return app
        return self._run(create, ["positions"])

    def recorded(self, app_id):
        row = self._run(lambda cur: one(cur, JOIN+" AND a.id=%s", (app_id,)))
        return Reference.from_row(self.namespace, row) if row else None

    def complete(self, app_id, attachment_id, token, data):
        """T3. Unknown commit outcomes must first be checked with recorded()."""
        source = self._run(lambda cur: one(cur, "SELECT submitted_at FROM applications WHERE id=%s", (app_id,)))
        if not source or not token:
            raise ValueError("application or lease")
        facts = prepare(data, source["submitted_at"])
        sha = content_hash(facts["raw_text"])
        artifact = self.artifacts.put(facts)
        fields = projection(facts, sha, artifact)
        def finish(cur):
            app = one(cur, "SELECT * FROM applications WHERE id=%s FOR UPDATE", (app_id,))
            args = (attachment_id, app_id, app["source_mail_id"], token)
            condition = ("id=%s AND application_id=%s AND mail_id=%s AND is_primary=1 AND lease_token=%s "
                         "AND process_status='PROCESSING' AND process_stage='PERSISTENCE' "
                         "AND lease_expires_at>UTC_TIMESTAMP(6) AND storage_status='AVAILABLE'")
            if (app["status"] != "PENDING" or app["submitted_at"] != source["submitted_at"]
                    or not one(cur, "SELECT id FROM mail_attachments WHERE "+condition+" FOR UPDATE", args)):
                raise ReviewRequired("STALE_TASK")
            cid = identity(cur, facts, app["submitted_at"])
            hits = versions(cur, cid, sha)
            if len(hits) > 1:
                raise ReviewRequired("VERSION_AMBIGUOUS")
            if hits:
                rid = hits.pop()
                prior = one(cur, "SELECT * FROM candidate_resume WHERE id=%s", (rid,))
                if prior["quality_status"] != "VALID" or contacts(prior) != contacts(facts):
                    raise ReviewRequired("VERSION_FACT_CONFLICT")
            else:
                stamp = one(cur, "SELECT UTC_TIMESTAMP(6) AS stamp")["stamp"]
                rid = insert(cur, "candidate_resume", dict(
                    fields, candidate_id=cid, content_sha256=sha, hash_version=HASH_VERSION,
                    initial_artifact_key=artifact+".json", resume_parse_time=stamp))
            cur.execute("UPDATE applications SET resume_id=%s,status='RECORDED' WHERE id=%s", (rid, app_id))
            cur.execute("UPDATE mail_attachments SET resume_id=%s,process_status='COMPLETED',process_stage='DONE',"
                        "completed_at=UTC_TIMESTAMP(6),structured_result_key=%s,lease_token=NULL,worker_id=NULL,"
                        "lease_expires_at=NULL,next_retry_at=NULL WHERE "+condition,
                        (rid, artifact+".json", *args))
            if cur.rowcount != 1:
                raise ReviewRequired("LEASE_EXPIRED")
            return Reference.from_row(self.namespace, one(cur, JOIN+" AND a.id=%s", (app_id,)))
        locks = [k+":"+facts[k] for k in ("phone", "email") if facts[k]]
        return self._run(finish, locks)

    def reparse(self, ref, data, *, request_token=None):
        """Compare-and-swap the current projection. Keep prior immutable facts available."""
        self._check(ref)
        original = self.artifacts.read(ref.fact_sha256)
        observed = datetime.fromisoformat(original["work_year_as_of"]+"T00:00:00")
        facts = prepare(data, observed)
        if contacts(original) != contacts(facts):
            raise ReviewRequired("IDENTITY_CHANGED")
        for group in ARRAYS:
            if len(facts[group] or []) < len(original[group] or []):
                raise ReviewRequired("QUALITY_REGRESSION")
        for field in ("degree", "college", "major", "work_year", "work_company", "work_position"):
            if original[field] and not facts[field]:
                raise ReviewRequired("QUALITY_REGRESSION")
        sha = content_hash(facts["raw_text"])
        artifact = self.artifacts.put(facts)
        fields = projection(facts, sha, artifact)
        def change(cur):
            one(cur, "SELECT id FROM applications WHERE id=%s FOR UPDATE", (ref.application_id,))
            one(cur, "SELECT id FROM candidates WHERE id=%s FOR UPDATE", (ref.candidate_id,))
            row = one(cur, JOIN+" AND a.id=%s FOR UPDATE", (ref.application_id,))
            if not row or Reference.from_row(self.namespace, row) != ref:
                raise ReviewRequired("STALE_REFERENCE")
            if request_token is not None:
                cur.execute("UPDATE mail_attachments SET checkpoint_meta=JSON_SET(checkpoint_meta,"
                            "'$.reparse.status','COMPLETED'),worker_id=NULL,lease_token=NULL,lease_expires_at=NULL "
                            "WHERE id=%s AND lease_token=%s AND lease_expires_at>UTC_TIMESTAMP(6) "
                            "AND checkpoint_meta->>'$.reparse.status'='RUNNING' AND storage_status='AVAILABLE'",
                            (ref.attachment_id, request_token))
                if cur.rowcount != 1:
                    raise ReviewRequired("REPARSE_LEASE_EXPIRED")
            if versions(cur, ref.candidate_id, sha) - {int(ref.resume_id)}:
                raise ReviewRequired("HASH_COLLISION")
            if artifact != ref.fact_sha256:
                assigns = ",".join(k+"=%s" for k in fields)
                cur.execute(f"UPDATE candidate_resume SET {assigns},parse_revision=parse_revision+1,"
                            "resume_parse_time=UTC_TIMESTAMP(6) WHERE id=%s", (*fields.values(), ref.resume_id))
            return Reference.from_row(self.namespace, one(cur, JOIN+" AND a.id=%s", (ref.application_id,)))
        return self._run(change)

    def _check(self, ref):
        if not isinstance(ref, Reference) or ref.namespace != self.namespace:
            raise ValueError("foreign or legacy reference")

    def resolve(self, ref, *, task_id=None, snapshot_key=None):
        """Resolve exact original metadata, never search by person/name or substitute another file."""
        self._check(ref)
        row = self._run(lambda cur: one(cur, JOIN+" AND a.id=%s", (ref.application_id,)))
        if not row or row["storage_status"] != "AVAILABLE":
            raise ReviewRequired("ORIGINAL_UNAVAILABLE")
        current = Reference.from_row(self.namespace, row)
        if snapshot_key is not None:
            self.facts(task_id, snapshot_key, ref)
        elif current != ref:
            raise ReviewRequired("STALE_REFERENCE")
        if (current.position_id, current.candidate_id, current.resume_id, current.attachment_id, current.file_sha256) != (
                ref.position_id, ref.candidate_id, ref.resume_id, ref.attachment_id, ref.file_sha256):
            raise ReviewRequired("REFERENCE_MISMATCH")
        return {k: row[k] for k in ("storage_key", "original_filename", "file_sha256")}

    def restore_original(self, ref, duplicate_attachment_id, storage_root, *, operator):
        """Internal repair only: bytes already republished in the controlled hash store."""
        self._check(ref)
        if not operator or not re.fullmatch("[0-9a-f]{64}", ref.file_sha256):
            raise ValueError("operator and digest required")
        root = Path(storage_root).resolve(strict=True)
        key = f"blobs/{ref.file_sha256[:2]}/{ref.file_sha256}"
        path = root / key
        if path.resolve() != path or not path.is_file():
            raise ReviewRequired("INVALID_REPAIR_PATH")
        with path.open("rb") as source:
            checksum = hashlib.sha256()
            for block in iter(lambda: source.read(65536), b""):
                checksum.update(block)
            size = source.tell()
        if checksum.hexdigest() != ref.file_sha256:
            raise ReviewRequired("WRONG_ORIGINAL")

        def restore(cur):
            row = one(cur, JOIN+" AND a.id=%s FOR UPDATE", (ref.application_id,))
            if not row or Reference.from_row(self.namespace, row) != ref or row["storage_status"] != "MISSING":
                raise ReviewRequired("NOT_REPAIRABLE")
            duplicate = one(cur, "SELECT f.id FROM mail_attachments f JOIN mail_receive_log m ON m.id=f.mail_id "
                            "JOIN applications a ON a.source_mail_id=m.duplicate_of WHERE a.id=%s AND f.id=%s "
                            "AND f.storage_status='AVAILABLE' AND f.file_sha256=%s AND f.file_size=%s "
                            "AND f.storage_key=%s FOR UPDATE", (ref.application_id, duplicate_attachment_id,
                                                               ref.file_sha256, size, key))
            if not duplicate:
                raise ReviewRequired("UNVERIFIED_DUPLICATE")
            cur.execute("UPDATE mail_attachments SET storage_key=%s,storage_status='AVAILABLE', "
                        "checkpoint_meta=JSON_SET(COALESCE(checkpoint_meta,JSON_OBJECT()),'$.repair',"
                        "JSON_OBJECT('operator',%s,'source',%s,'at',UTC_TIMESTAMP(6))) "
                        "WHERE id=%s AND file_size=%s", (key, operator, duplicate_attachment_id, ref.attachment_id, size))
            if cur.rowcount != 1:
                raise ReviewRequired("SIZE_MISMATCH")
        self._run(restore)

    def freeze(self, task_id, position_id, as_of, policy_sha256, months=6):
        if not task_id or type(position_id) is not int or position_id < 1 or not re.fullmatch("[0-9a-f]{64}", policy_sha256):
            raise ValueError("task, position and policy required")
        start, end = window(as_of, months)
        def select(cur):
            if not one(cur, "SELECT id FROM positions WHERE id=%s AND status='ACTIVE' FOR SHARE", (position_id,)):
                raise ValueError("unknown or inactive position")
            args = [position_id, end]
            if start is not None:
                args.append(start)
            cur.execute(pool_query(start is not None), args)
            return tuple(Reference.from_row(self.namespace, row) for row in cur.fetchall())
        members = self._run(select)
        snapshot = Snapshot(self.namespace, task_id, str(position_id), start.isoformat()+"Z" if start else None,
                            end.isoformat()+"Z", policy_sha256, members)
        return self.artifacts.save(snapshot)

    def restore(self, task_id, key):
        return self.artifacts.restore(key, self.namespace, task_id)

    def facts(self, task_id, key, ref):
        self._check(ref)
        if ref not in self.restore(task_id, key).members:
            raise ValueError("outside snapshot")
        return self.artifacts.read(ref.fact_sha256)
