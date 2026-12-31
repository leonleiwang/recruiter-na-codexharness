"""Owner-scoped hiring-request persistence for Recruiter-Na v5.

The store intentionally keeps hiring-manager workflow state separate from the
resume database. Every public read/write requires ``owner_staff_id`` so a
hiring manager cannot enumerate another person's requests by guessing IDs.
"""
from __future__ import annotations

import json
from datetime import datetime
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "workspace" / "hiring_manager_requests.sqlite3"


STATUSES = {
    "DRAFT",
    "JD_READY",
    "SCREENING",
    "EVALUATION_PENDING",
    "CANDIDATES_READY",
    "REVIEWING_CANDIDATES",
    "WAITING_HR_SOURCING",
    "NEW_CANDIDATES_AVAILABLE",
    "SELECTED",
    "PAUSED",
    "CANCELLED",
    "CLOSED",
    "DELETED",
}


class ScreeningSnapshotChanged(ValueError):
    def __init__(self):
        super().__init__("SCREENING_SNAPSHOT_CHANGED")


class RequestCancelled(PermissionError):
    """A cancelled request may only be deleted, never resumed by a late write."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except Exception:
        return fallback


class HiringRequestRepository:
    def __init__(self, db_path: str | Path | None = None):
        configured = db_path or os.environ.get("RECRUITER_REQUEST_DB") or DEFAULT_DB
        self.path = Path(configured)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._migrate_v5_legacy_recommendation_snapshots()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _update_owned(conn: sqlite3.Connection, statement: str, values: Any) -> None:
        # All business updates end with the request and owner parameters. Keep
        # the status check in the write, even when a worker read the row earlier.
        if conn.execute(statement + " AND status!='CANCELLED'", values).rowcount != 1:
            row = conn.execute(
                "SELECT status FROM recruitment_requests WHERE request_id=? AND owner_staff_id=?",
                values[-2:],
            ).fetchone()
            if row and row["status"] == "CANCELLED":
                raise RequestCancelled("REQUEST_CANCELLED")
            raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS recruitment_requests (
                    request_id TEXT PRIMARY KEY,
                    owner_staff_id TEXT NOT NULL,
                    owner_conversation_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    position_title TEXT NOT NULL DEFAULT '',
                    profile_match_status TEXT NOT NULL DEFAULT 'UNASSESSED',
                    profile_id TEXT NOT NULL DEFAULT '',
                    profile_confidence REAL,
                    profile_reason TEXT NOT NULL DEFAULT '',
                    request_json TEXT NOT NULL DEFAULT '{}',
                    jd_json TEXT NOT NULL DEFAULT '{}',
                    ranking_json TEXT NOT NULL DEFAULT '[]',
                    recommendation_cursor INTEGER NOT NULL DEFAULT 0,
                    recommended_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
                    selected_candidate_id TEXT NOT NULL DEFAULT '',
                    last_screen_resume_count INTEGER NOT NULL DEFAULT 0,
                    sourcing_status TEXT NOT NULL DEFAULT '',
                    hr_owner TEXT NOT NULL DEFAULT '',
                    hr_note TEXT NOT NULL DEFAULT '',
                    last_sourced_at TEXT NOT NULL DEFAULT '',
                    new_resume_count INTEGER NOT NULL DEFAULT 0,
                    previous_status TEXT NOT NULL DEFAULT '',
                    trace_dir TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_requests_owner_updated
                    ON recruitment_requests(owner_staff_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS recruitment_request_context (
                    owner_staff_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL REFERENCES recruitment_requests(request_id)
                );
                CREATE TABLE IF NOT EXISTS recruitment_request_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    owner_staff_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(request_id) REFERENCES recruitment_requests(request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_request_events_request
                    ON recruitment_request_events(request_id, event_id);
                """
            )

    @staticmethod
    def _is_v5_recommendation_snapshot(value: str | None) -> bool:
        rows = _loads(value, [])
        if not isinstance(rows, list) or not rows:
            return False
        return all(
            isinstance(row, dict)
            and row.get("decision") == "pass"
            and isinstance(row.get("recommendation_order"), int)
            for row in rows
        )

    def _migrate_v5_legacy_recommendation_snapshots(self) -> int:
        """Invalidate only in-progress v4 candidate-score snapshots.

        v5 deliberately keeps the ``ranking_json`` column for schema safety, but
        its payload is a recommendation-order snapshot. A v4 score snapshot may
        otherwise leak into ``换一批`` after upgrade. Completed/selected history
        is not rewritten.
        """
        migrated = 0
        candidate_states = {"CANDIDATES_READY", "REVIEWING_CANDIDATES"}
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT request_id, owner_staff_id, status, previous_status, ranking_json
                   FROM recruitment_requests
                   WHERE ranking_json IS NOT NULL AND ranking_json != '[]'"""
            ).fetchall()
            for row in rows:
                status = str(row["status"] or "")
                previous = str(row["previous_status"] or "")
                active_legacy = status in candidate_states or (status == "PAUSED" and previous in candidate_states)
                if not active_legacy or self._is_v5_recommendation_snapshot(row["ranking_json"]):
                    continue
                conn.execute(
                    """UPDATE recruitment_requests
                       SET status='JD_READY', ranking_json='[]', recommendation_cursor=0,
                           recommended_candidate_ids_json='[]', previous_status='', trace_dir='',
                           sourcing_status='', new_resume_count=0, updated_at=?
                       WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'""",
                    (_now(), row["request_id"], row["owner_staff_id"]),
                )
                self._event(
                    conn, row["request_id"], row["owner_staff_id"],
                    "V5_LEGACY_RECOMMENDATION_INVALIDATED",
                    {"from_status": status, "reason": "V4_SCORE_SNAPSHOT_INCOMPATIBLE_WITH_V5_DECISION"},
                )
                migrated += 1
        return migrated

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        owner = str(out.get("owner_staff_id") or "")
        out["creator_oa_account"] = owner.removeprefix("dingtalk:")
        out["request"] = _loads(out.pop("request_json", None), {})
        out["jd"] = _loads(out.pop("jd_json", None), {})
        out["ranking"] = _loads(out.pop("ranking_json", None), [])
        out["recommended_candidate_ids"] = _loads(out.pop("recommended_candidate_ids_json", None), [])
        # Convenience projection for common fields stored in request JSON.
        for key, value in out["request"].get("fields", {}).items():
            out.setdefault(key, value)
        return out

    def _event(self, conn: sqlite3.Connection, request_id: str, owner: str, event_type: str, payload: Any = None) -> None:
        conn.execute(
            "INSERT INTO recruitment_request_events(request_id, owner_staff_id, event_type, payload_json, created_at) VALUES(?,?,?,?,?)",
            (request_id, owner, event_type, _j(payload or {}), _now()),
        )

    def create(self, owner_staff_id: str, data: dict[str, Any], owner_conversation_id: str = "") -> dict[str, Any]:
        owner = str(owner_staff_id or "").strip()
        if not owner:
            raise ValueError("OWNER_STAFF_ID_REQUIRED")
        request_id = data.get("request_id") or f"REQ-{time.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"
        fields = dict(data.get("fields") or {})
        if data.get("position_title") and not fields.get("position_title"):
            fields["position_title"] = data["position_title"]
        request_payload = {
            "fields": fields,
            "provided_fields": list(data.get("provided_fields") or (["position_title"] if fields.get("position_title") else [])),
            "profile_match": dict(data.get("profile_match") or {"status": "UNASSESSED"}),
        }
        for key in ("notes", "source_text"):
            if key in data:
                request_payload[key] = data[key]
        now = _now()
        status = str(data.get("status") or "DRAFT")
        if status not in STATUSES:
            raise ValueError("REQUEST_STATUS_INVALID")
        profile_match = request_payload["profile_match"]
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO recruitment_requests(
                    request_id, owner_staff_id, owner_conversation_id, status, position_title,
                    profile_match_status, profile_id, profile_confidence, profile_reason,
                    request_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    request_id, owner, owner_conversation_id, status, fields.get("position_title", ""),
                    profile_match.get("status", "UNASSESSED"), profile_match.get("profile_id", ""),
                    profile_match.get("confidence"), profile_match.get("reason", ""), _j(request_payload), now, now,
                ),
            )
            self._event(conn, request_id, owner, "REQUEST_CREATED", {"status": status})
            self._set_focus(conn, owner, request_id)
        return self.get_for_owner(owner, request_id) or {}

    @staticmethod
    def _set_focus(conn: sqlite3.Connection, owner: str, request_id: str) -> None:
        changed = conn.execute(
            "INSERT INTO recruitment_request_context(owner_staff_id, request_id) "
            "SELECT owner_staff_id, request_id FROM recruitment_requests "
            "WHERE request_id=? AND owner_staff_id=? AND status!='DELETED' "
            "ON CONFLICT(owner_staff_id) DO UPDATE SET request_id=excluded.request_id",
            (request_id, owner),
        )
        if changed.rowcount != 1:
            raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")

    def focus_for_owner(self, owner: str, request_id: str) -> None:
        with self._connect() as conn:
            self._set_focus(conn, owner, request_id)

    def focused_for_owner(self, owner: str, statuses: Iterable[str] | None = None) -> dict[str, Any] | None:
        sql = ("SELECT r.* FROM recruitment_requests r JOIN recruitment_request_context c "
               "ON c.request_id=r.request_id AND c.owner_staff_id=r.owner_staff_id "
               "WHERE r.owner_staff_id=? AND r.status!='DELETED'")
        params: list[Any] = [owner]
        if statuses:
            values = list(statuses)
            sql += " AND r.status IN (" + ",".join("?" for _ in values) + ")"
            params.extend(values)
        with self._connect() as conn:
            return self._row(conn.execute(sql, params).fetchone())

    def get_for_owner(self, owner_staff_id: str, request_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM recruitment_requests WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                (request_id, owner_staff_id),
            ).fetchone()
        return self._row(row)

    def latest_for_owner(self, owner_staff_id: str, statuses: Iterable[str] | None = None) -> dict[str, Any] | None:
        items = self.list_for_owner(owner_staff_id, statuses=statuses, limit=1)
        return items[0] if items else None

    def list_for_owner(self, owner_staff_id: str, statuses: Iterable[str] | None = None, limit: int = 50) -> list[dict[str, Any]]:
        params: list[Any] = [owner_staff_id]
        sql = "SELECT * FROM recruitment_requests WHERE owner_staff_id=? AND status!='DELETED'"
        values = list(statuses or [])
        if values:
            sql += " AND status IN (" + ",".join("?" for _ in values) + ")"
            params.extend(values)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row(r) for r in rows if r is not None]

    def update_for_owner(self, owner_staff_id: str, request_id: str, *, request: dict[str, Any] | None = None,
                         jd: dict[str, Any] | None = None, status: str | None = None,
                         trace_dir: str | None = None, event_type: str = "REQUEST_UPDATED",
                         extra: dict[str, Any] | None = None,
                         reset_screening: bool = False, expected_revision: int | None = None) -> dict[str, Any]:
        current = self.get_for_owner(owner_staff_id, request_id)
        if current is None:
            raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")
        if status is not None and status not in STATUSES:
            raise ValueError("REQUEST_STATUS_INVALID")
        revision = current["request"].get("screening_revision", 0)
        req = dict(request if request is not None else current["request"])
        if expected_revision is None:
            expected_revision = req.get("screening_revision", 0)
        if expected_revision != revision:
            raise ScreeningSnapshotChanged()
        if reset_screening:
            req["screening_revision"] = revision + 1
        jd_value = jd if jd is not None else current["jd"]
        profile_match = req.get("profile_match") or {}
        fields = req.get("fields") or {}
        assignments = {
            "request_json": _j(req),
            "jd_json": _j(jd_value),
            "position_title": str(fields.get("position_title") or current.get("position_title") or ""),
            "profile_match_status": str(profile_match.get("status") or current.get("profile_match_status") or "UNASSESSED"),
            "profile_id": str(profile_match.get("profile_id") or current.get("profile_id") or ""),
            "profile_confidence": profile_match.get("confidence"),
            "profile_reason": str(profile_match.get("reason") or ""),
            "status": status or current["status"],
            "trace_dir": trace_dir if trace_dir is not None else current.get("trace_dir", ""),
            "updated_at": _now(),
        }
        if reset_screening:
            old_snapshot = req.pop("intake_snapshot", None)
            if old_snapshot:
                req.setdefault("intake_snapshot_history", []).append(old_snapshot)
            for key in ("candidate_contact", "pending_evaluations", "screening_summary",
                        "last_batch_candidate_ids", "last_tier_view", "trace_dirs", "temp_policy_confirmed_hash"):
                req.pop(key, None)
            assignments.update({
                "request_json": _j(req),
                "selected_candidate_id": "",
                "previous_status": "",
                "sourcing_status": "",
                "trace_dir": "",
                "new_resume_count": 0,
                "ranking_json": "[]",
                "recommended_candidate_ids_json": "[]",
                "recommendation_cursor": 0,
                "last_screen_resume_count": 0,
            })
        if extra:
            allowed = {
                "sourcing_status", "hr_owner", "hr_note", "last_sourced_at", "new_resume_count",
                "previous_status", "selected_candidate_id", "last_screen_resume_count",
            }
            for key, value in extra.items():
                if key in allowed:
                    assignments[key] = value
        sql = "UPDATE recruitment_requests SET " + ", ".join(f"{k}=?" for k in assignments) + " WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            latest = self._locked_request(conn, owner_staff_id, request_id)
            self._check_revision(latest, revision)
            if event_type == "SCREENING_STARTED" and latest["status"] != current["status"]:
                raise ScreeningSnapshotChanged()
            self._update_owned(conn, sql, [*assignments.values(), request_id, owner_staff_id])
            self._event(conn, request_id, owner_staff_id, event_type, {"status": assignments["status"]})
            return self._locked_request(conn, owner_staff_id, request_id)

    def _locked_request(self, conn, owner, request_id):
        row = self._row(conn.execute(
            "SELECT * FROM recruitment_requests WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
            (request_id, owner),
        ).fetchone())
        if row is None:
            raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")
        return row

    @staticmethod
    def _check_revision(row, expected):
        if row["status"] == "CANCELLED":
            raise RequestCancelled("REQUEST_CANCELLED")
        if expected is not None and row["request"].get("screening_revision", 0) != expected:
            raise ScreeningSnapshotChanged()

    def bind_intake_snapshot(self, owner_staff_id, request_id, expected, binding, *, expected_revision=0):
        normalized = json.loads(_j(binding))
        expected_norm = json.loads(_j(expected)) if expected is not None else None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._locked_request(conn, owner_staff_id, request_id)
            self._check_revision(row, expected_revision)
            payload = row["request"]
            current = payload.get("intake_snapshot")
            if current != expected_norm:
                if current == normalized:
                    return current
                raise ValueError("SNAPSHOT_BIND_CONFLICT")
            if current:
                payload.setdefault("intake_snapshot_history",[]).append(current)
            payload["intake_snapshot"] = normalized
            payload.setdefault("fields", {})["position_id"] = normalized["position_id"]
            self._update_owned(conn, "UPDATE recruitment_requests SET request_json=?,status='SCREENING',updated_at=? WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                               (_j(payload),_now(),request_id,owner_staff_id))
            self._event(conn,request_id,owner_staff_id,"INTAKE_SNAPSHOT_BOUND",{"key":normalized["key"]})
            return normalized

    def bind_intake_pool(self, owner, request_id, binding, refs):
        normalized = json.loads(_j(binding))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._locked_request(conn, owner, request_id)
            current = row["request"].get("intake_snapshot") or {}
            if not current or any(current.get(k) != v for k, v in normalized.items() if k != "pool_refs"):
                raise ScreeningSnapshotChanged()
            payload = row["request"]
            if "pool_refs" not in current:
                current["pool_refs"] = refs
                self._update_owned(conn,"UPDATE recruitment_requests SET request_json=?,updated_at=? WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                                   (_j(payload),_now(),request_id,owner))
            return current

    def set_recommendations_for_owner(self, owner_staff_id: str, request_id: str, recommendations: list[dict[str, Any]], *, resume_count: int,
                                      trace_dir: str = "", pending_evaluations: list[dict[str, Any]] | None = None,
                                      append: bool = False, intake_binding=None, expected_revision=None,
                                      preserve_shown: bool = False) -> dict[str, Any]:
        """Atomically persist results; targeted retries never reset the shown snapshot."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._row(conn.execute(
                "SELECT * FROM recruitment_requests WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                (request_id, owner_staff_id),
            ).fetchone())
            if current is None:
                raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")
            self._check_revision(current, expected_revision)
            if intake_binding is not None:
                if current["request"].get("intake_snapshot") != intake_binding:
                    raise ScreeningSnapshotChanged()
                if not append and current["status"] != "SCREENING":
                    raise ValueError("SCREENING_ALREADY_FINISHED")
            if preserve_shown and not append:
                shown_ids = set(current["recommended_candidate_ids"])
                old_ranking = [r for r in current["ranking"] if r["candidate_id"] in shown_ids]
                cursor = len(old_ranking)
            else:
                cursor = int(current.get("recommendation_cursor") or 0) if append else 0
                old_ranking = list(current["ranking"]) if append else []
            shown_prefix = old_ranking[:cursor]
            unseen_tail = old_ranking[cursor:] if append else []
            known = {x["candidate_id"] for x in old_ranking}
            for item in recommendations:
                if item["candidate_id"] not in known:
                    unseen_tail.append(dict(item))
                    known.add(item["candidate_id"])
            if append and unseen_tail:
                from rn.resume_screening.decision.candidate_decision_v5 import recommendation_order_key
                _tier_rank = {"T1": 0, "T2": 1, "T3": 2, "LOW": 3}
                has_tiered_tail = any(
                    str(item.get("final_tier") or "").upper() in _tier_rank
                    for item in unseen_tail
                )
                unseen_tail = [
                    item
                    for _, item in sorted(
                        enumerate(unseen_tail),
                        key=lambda pair: (
                            (_tier_rank.get(str(pair[1].get("final_tier") or "T2").upper(), 4), recommendation_order_key(pair[1], pair[0]))
                            if has_tiered_tail
                            else recommendation_order_key(pair[1], pair[0])
                        ),
                    )
                ]
            ranking = [
                {**item, "recommendation_order": idx}
                for idx, item in enumerate([*shown_prefix, *unseen_tail], 1)
            ]
            payload = dict(current["request"])
            if trace_dir:
                if append or preserve_shown:
                    old_dirs = list(payload.get("trace_dirs") or [])
                    prev_dir = str(current.get("trace_dir") or "").strip()
                    if prev_dir and prev_dir not in old_dirs:
                        old_dirs.append(prev_dir)
                    if trace_dir not in old_dirs:
                        old_dirs.append(trace_dir)
                    payload["trace_dirs"] = old_dirs
                else:
                    payload["trace_dirs"] = [trace_dir]
            if pending_evaluations is not None:
                payload["pending_evaluations"] = pending_evaluations
            self._update_owned(conn,
                """UPDATE recruitment_requests SET ranking_json=?, recommendation_cursor=?,
                   request_json=?, last_screen_resume_count=?, status=?, trace_dir=?, updated_at=?
                   WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'""",
                (_j(ranking), cursor, _j(payload),
                 int(resume_count), "CANDIDATES_READY", trace_dir, _now(), request_id, owner_staff_id),
            )
            self._event(conn, request_id, owner_staff_id, "RECOMMENDATION_SNAPSHOT_CREATED",
                        {"count": len(ranking), "resume_count": resume_count})
            return self._locked_request(conn, owner_staff_id, request_id)

    def set_ranking_for_owner(self, owner_staff_id: str, request_id: str, ranking: list[dict[str, Any]], *, resume_count: int,
                              trace_dir: str = "") -> dict[str, Any]:
        current = self.get_for_owner(owner_staff_id, request_id)
        if current is None:
            raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")
        seen = list(current.get("recommended_candidate_ids") or [])
        with self._connect() as conn:
            self._update_owned(conn,
                """UPDATE recruitment_requests SET ranking_json=?, recommendation_cursor=0,
                   recommended_candidate_ids_json=?, last_screen_resume_count=?, status=?, trace_dir=?, updated_at=?
                   WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'""",
                (_j(ranking), _j(seen), int(resume_count), "CANDIDATES_READY", trace_dir, _now(), request_id, owner_staff_id),
            )
            self._event(conn, request_id, owner_staff_id, "RANKING_SNAPSHOT_CREATED", {"count": len(ranking), "resume_count": resume_count})
        return self.get_for_owner(owner_staff_id, request_id) or {}

    def next_batch(self, owner_staff_id: str, request_id: str, batch_size: int = 3, *, expected_revision=None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._locked_request(conn, owner_staff_id, request_id)
            if current["status"] in {"CANCELLED", "SCREENING"}:
                return []
            self._check_revision(current, expected_revision)

            ranking = list(current["ranking"])
            cursor = int(current.get("recommendation_cursor") or 0)
            recommended = list(current["recommended_candidate_ids"])
            seen = set(recommended)
            batch = []
            scan = cursor
            wanted = max(1, int(batch_size))
            while scan < len(ranking) and len(batch) < wanted:
                item = ranking[scan]
                scan += 1
                cid = str(item.get("candidate_id") or "")
                if not cid or cid in seen:
                    continue
                batch.append(item)
                seen.add(cid)
                recommended.append(cid)
            new_cursor = scan
            new_status = "REVIEWING_CANDIDATES" if batch else (
                "EVALUATION_PENDING" if current["request"].get("pending_evaluations") else "WAITING_HR_SOURCING")
            payload = dict(current["request"])
            if batch:
                payload["last_batch_candidate_ids"] = [x["candidate_id"] for x in batch]
            self._update_owned(conn,
                "UPDATE recruitment_requests SET recommendation_cursor=?, recommended_candidate_ids_json=?, request_json=?, status=?, sourcing_status=?, updated_at=? WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                (new_cursor, _j(recommended), _j(payload), new_status, "WAITING_HR_SOURCING" if new_status == "WAITING_HR_SOURCING" else "", _now(), request_id, owner_staff_id),
            )
            self._event(conn, request_id, owner_staff_id, "CANDIDATE_BATCH_SHOWN", {"candidate_ids": [x.get("candidate_id") for x in batch]})
        return batch

    def next_tier_batch(
        self,
        owner_staff_id: str,
        request_id: str,
        *,
        target_tier: str | None = None,
        expected_revision=None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return next adaptive tier slice (full <=4, compact 5-8, paginate 5 when >8).

        Legacy snapshots without `tier_mode` fall back cleanly to `next_batch(size=3)`.
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._locked_request(conn, owner_staff_id, request_id)
            if current["status"] in {"CANCELLED", "SCREENING"}:
                return [], {}
            self._check_revision(current, expected_revision)
            summary = current["request"].get("screening_summary") or {}
            tier_mode = str(summary.get("tier_mode") or "").strip()
            if not tier_mode:
                has_tiered_items = any(str(x.get("final_tier") or "") in {"T1", "T2", "T3", "LOW"} for x in current["ranking"])
                if not has_tiered_items:
                    # Fallback outside the write transaction to reuse next_batch logic.
                    tier_mode = ""
                else:
                    tier_mode = "deterministic_v1"

        if not tier_mode:
            return self.next_batch(owner_staff_id, request_id, 3, expected_revision=expected_revision), {}

        tier_order = ("T1", "T2")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._locked_request(conn, owner_staff_id, request_id)
            if current["status"] in {"CANCELLED", "SCREENING"}:
                return [], {}
            self._check_revision(current, expected_revision)

            ranking = list(current["ranking"])
            recommended = list(current["recommended_candidate_ids"])
            seen = set(recommended)

            buckets: dict[str, list[dict[str, Any]]] = {t: [] for t in tier_order}
            for item in ranking:
                t = str(item.get("final_tier") or "T2").upper()
                if t == "T3":
                    t = "T2"
                if t not in buckets:
                    continue
                buckets[t].append(item)

            chosen_tier: str | None = None
            revisit = False
            req_tier = str(target_tier or "").strip().upper()
            if req_tier == "T3":
                req_tier = "T2"
            if req_tier in buckets:
                chosen_tier = req_tier
                unseen_in_tier = [x for x in buckets[req_tier] if str(x.get("candidate_id") or "") not in seen]
                if not unseen_in_tier and buckets[req_tier]:
                    revisit = True
            else:
                for t in tier_order:
                    if any(str(x.get("candidate_id") or "") not in seen for x in buckets[t]):
                        chosen_tier = t
                        break

            if req_tier in buckets and not buckets[req_tier]:
                remaining_tiers = [
                    t for t in tier_order
                    if t != req_tier and any(str(x.get("candidate_id") or "") not in seen for x in buckets[t])
                ]
                return [], {
                    "tier_mode": tier_mode,
                    "tier": req_tier,
                    "display_mode": "full",
                    "page": 0,
                    "total_pages": 0,
                    "tier_total": 0,
                    "empty_tier": True,
                    "revisit": False,
                    "has_more_in_tier": False,
                    "remaining_tiers": remaining_tiers,
                }

            if chosen_tier is None or not buckets[chosen_tier]:
                new_status = (
                    "EVALUATION_PENDING"
                    if current["request"].get("pending_evaluations")
                    else "WAITING_HR_SOURCING"
                )
                self._update_owned(
                    conn,
                    "UPDATE recruitment_requests SET status=?, sourcing_status=?, updated_at=? "
                    "WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                    (
                        new_status,
                        "WAITING_HR_SOURCING" if new_status == "WAITING_HR_SOURCING" else "",
                        _now(),
                        request_id,
                        owner_staff_id,
                    ),
                )
                return [], {
                    "tier_mode": tier_mode,
                    "tier": req_tier or "DONE",
                    "display_mode": "full",
                    "page": 0,
                    "total_pages": 0,
                    "tier_total": 0,
                    "revisit": False,
                    "has_more_in_tier": False,
                    "remaining_tiers": [],
                }

            tier_items = buckets[chosen_tier]
            tier_total = len(tier_items)
            if tier_total <= 4:
                page_size = tier_total
                display_mode = "full"
            elif tier_total <= 5:
                page_size = tier_total
                display_mode = "compact"
            else:
                page_size = 5
                display_mode = "compact"

            total_pages = (tier_total + page_size - 1) // page_size
            if revisit:
                prev_view = current["request"].get("last_tier_view") or {}
                if total_pages > 1 and str(prev_view.get("tier") or "").upper() == chosen_tier:
                    page_num = (int(prev_view.get("page") or 1) % total_pages) + 1
                else:
                    page_num = 1
                start = (page_num - 1) * page_size
                batch = tier_items[start: start + page_size]
                shown_in_tier = start + len(batch)
            else:
                unseen_items = [x for x in tier_items if str(x.get("candidate_id") or "") not in seen]
                already_shown_count = tier_total - len(unseen_items)
                page_num = (already_shown_count // page_size) + 1
                batch = unseen_items[:page_size]
                for x in batch:
                    cid = str(x.get("candidate_id") or "")
                    if cid and cid not in seen:
                        seen.add(cid)
                        recommended.append(cid)
                shown_in_tier = already_shown_count + len(batch)

            has_more_in_tier = shown_in_tier < tier_total
            remaining_tiers = [
                t for t in tier_order
                if t != chosen_tier and any(str(x.get("candidate_id") or "") not in seen for x in buckets[t])
            ]
            tier_view = {
                "tier_mode": tier_mode,
                "tier": chosen_tier,
                "display_mode": display_mode,
                "page": page_num,
                "total_pages": total_pages,
                "tier_total": tier_total,
                "revisit": revisit,
                "has_more_in_tier": has_more_in_tier,
                "remaining_tiers": remaining_tiers,
            }

            payload = dict(current["request"])
            payload["last_batch_candidate_ids"] = [str(x.get("candidate_id") or "") for x in batch]
            payload["last_tier_view"] = tier_view
            self._update_owned(
                conn,
                "UPDATE recruitment_requests SET recommended_candidate_ids_json=?, request_json=?, "
                "status='REVIEWING_CANDIDATES', sourcing_status='', updated_at=? "
                "WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                (_j(recommended), _j(payload), _now(), request_id, owner_staff_id),
            )
            self._event(
                conn,
                request_id,
                owner_staff_id,
                "CANDIDATE_BATCH_SHOWN",
                {"candidate_ids": [x.get("candidate_id") for x in batch], "tier": chosen_tier, "page": page_num},
            )
            return batch, tier_view

    def select_candidate(self, owner_staff_id: str, request_id: str, candidate_id: str, *,
                         expected_revision=None, contact_name: str | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._locked_request(conn, owner_staff_id, request_id)
            self._check_revision(current, expected_revision)
            if candidate_id not in current["recommended_candidate_ids"]:
                raise ValueError("CANDIDATE_NOT_RECOMMENDED_TO_OWNER")
            payload = current["request"]
            if contact_name is not None:
                payload["candidate_contact"] = {
                    "status": "AWAITING_CONFIRMATION", "candidate_id": candidate_id, "candidate_name": contact_name,
                }
            self._update_owned(conn,
                "UPDATE recruitment_requests SET selected_candidate_id=?, request_json=?, status='SELECTED', "
                "updated_at=? WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                (candidate_id, _j(payload), _now(), request_id, owner_staff_id),
            )
            self._event(conn, request_id, owner_staff_id, "CANDIDATE_SELECTED", {"candidate_id": candidate_id})
            if contact_name is not None:
                self._event(conn, request_id, owner_staff_id, "CANDIDATE_CONTACT_PENDING_HR", {"status": "SELECTED"})
            return self._locked_request(conn, owner_staff_id, request_id)

    def delete_for_owner(self, owner_staff_id: str, request_id: str) -> None:
        """Hide only this owner's request, retaining a deletion audit tombstone."""
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE recruitment_requests SET status='DELETED', updated_at=? "
                "WHERE request_id=? AND owner_staff_id=? AND status!='DELETED'",
                (_now(), request_id, owner_staff_id),
            )
            if changed.rowcount != 1:
                raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")
            conn.execute("DELETE FROM recruitment_request_context WHERE owner_staff_id=? AND request_id=?",
                         (owner_staff_id, request_id))
            self._event(conn, request_id, owner_staff_id, "REQUEST_DELETED")

    def events_for_owner(self, owner_staff_id: str, request_id: str) -> list[dict[str, Any]]:
        if self.get_for_owner(owner_staff_id, request_id) is None:
            raise PermissionError("REQUEST_NOT_FOUND_OR_NOT_OWNED")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT event_type,payload_json,created_at FROM recruitment_request_events WHERE request_id=? AND owner_staff_id=? ORDER BY event_id",
                (request_id, owner_staff_id),
            ).fetchall()
        return [{"event_type": r["event_type"], "payload": _loads(r["payload_json"], {}), "created_at": r["created_at"]} for r in rows]
