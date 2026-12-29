"""Build DingTalk Notable row deep links for synced 「简历表」 records."""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import quote, urlencode

_NOTABLE_RECORD_URL = "https://alidocs.dingtalk.com/notable/record"
_INTAKE_CID_RE = re.compile(r"^INTAKE-[^-]+-(\d+)$")


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    if isinstance(value, list):
        return "、".join(_cell_text(x) for x in value if _cell_text(x))
    return str(value).strip()


def _numeric_key(value: str) -> tuple[int, str]:
    return (int(value), value) if value.isdigit() else (-1, value)


def build_notable_record_url(
    base_id: str,
    sheet_id: str,
    row_id: str,
    view_id: str = "",
) -> str:
    base = str(base_id or "").strip()
    sheet = str(sheet_id or "").strip()
    row = str(row_id or "").strip()
    view = str(view_id or "").strip()
    if not (base and sheet and row):
        return ""
    params: dict[str, str] = {
        "dentryUuid": base,
        "rowId": row,
        "sheetId": sheet,
    }
    if view:
        params["viewId"] = view
    params["ddtab"] = "true"
    return f"{_NOTABLE_RECORD_URL}?{urlencode(params)}#row={quote(row, safe='')}"


def extract_intake_candidate_id(candidate_id: str) -> str:
    cid = str(candidate_id or "").strip()
    if not cid:
        return ""
    match = _INTAKE_CID_RE.match(cid)
    if match:
        return match.group(1)
    return cid if cid.isdigit() else ""


class NotableResumeLinkResolver:
    """Resolve a candidate/resume to its DingTalk Notable 「简历表」 row URL."""

    def __init__(
        self,
        base_id: str,
        *,
        view_id: str = "",
        sheet_name: str = "简历表",
        client_factory: Callable[[], Any] | None = None,
        ttl_seconds: float = 300.0,
        refresh_cooldown_seconds: float = 15.0,
    ) -> None:
        self.base_id = str(base_id or "").strip()
        self.view_id = str(view_id or "").strip()
        self.sheet_name = str(sheet_name or "简历表").strip()
        self._client_factory = client_factory
        self._ttl = max(1.0, float(ttl_seconds))
        self._cooldown = max(0.0, float(refresh_cooldown_seconds))
        self._lock = threading.Lock()
        self._sheet_id = ""
        self._by_resume_id: dict[str, str] = {}
        self._by_candidate_id: dict[str, str] = {}
        self._loaded_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.base_id and self._client_factory is not None)

    @classmethod
    def from_env(cls) -> NotableResumeLinkResolver:
        base_id = (os.environ.get("DINGTALK_NOTABLE_BASE_ID") or "").strip()
        view_id = (os.environ.get("DINGTALK_NOTABLE_RESUME_VIEW_ID") or "").strip()
        mcp_url = (os.environ.get("DINGTALK_NOTABLE_MCP_URL") or "").strip()
        has_openapi = bool(
            (os.environ.get("DINGTALK_CLIENT_ID") or "").strip()
            and (os.environ.get("DINGTALK_CLIENT_SECRET") or "").strip()
            and (
                (os.environ.get("DINGTALK_NOTABLE_OPERATOR_ID") or "").strip()
                or (os.environ.get("DINGTALK_NOTABLE_OPERATOR_STAFF_ID") or "").strip()
            )
        )
        client_factory: Callable[[], Any] | None = None
        if base_id and (mcp_url or has_openapi):
            def _make_client() -> Any:
                from rn.notable_sync.__main__ import _build_client

                return _build_client()

            client_factory = _make_client
        return cls(base_id, view_id=view_id, client_factory=client_factory)

    def _refresh(self) -> None:
        if not self.enabled or self._client_factory is None:
            return
        try:
            client = self._client_factory()
            sheets = client.list_sheets()
            target = next(
                (s for s in sheets if str(s.get("name") or "").strip() == self.sheet_name),
                None,
            )
            sheet_id = str((target or {}).get("id") or "").strip()
            if not sheet_id:
                self._loaded_at = time.monotonic()
                return
            records = client.list_all_records(sheet_id)
            by_resume_id: dict[str, str] = {}
            by_candidate_id: dict[str, str] = {}
            best_resume_for_candidate: dict[str, tuple[int, str]] = {}
            for rec in records:
                row_id = str(rec.get("id") or "").strip()
                fields = rec.get("fields") or {}
                if not row_id or not isinstance(fields, dict):
                    continue
                rid = _cell_text(fields.get("简历ID"))
                cid = _cell_text(fields.get("候选人ID"))
                if rid:
                    by_resume_id[rid] = row_id
                if cid:
                    rk = _numeric_key(rid)
                    prev = best_resume_for_candidate.get(cid)
                    if prev is None or rk >= prev:
                        best_resume_for_candidate[cid] = rk
                        by_candidate_id[cid] = row_id
            self._sheet_id = sheet_id
            self._by_resume_id = by_resume_id
            self._by_candidate_id = by_candidate_id
            self._loaded_at = time.monotonic()
        except Exception as exc:
            print(
                f"[notable-links] refresh_failed err={type(exc).__name__}",
                file=sys.stderr,
                flush=True,
            )
            if self._loaded_at == 0.0:
                self._loaded_at = time.monotonic()

    def _lookup(self, candidate: dict[str, Any], resume_id: str) -> str:
        rid = str(resume_id or candidate.get("resume_id") or "").strip()
        if rid:
            return self._by_resume_id.get(rid, "")
        cid = extract_intake_candidate_id(str(candidate.get("candidate_id") or ""))
        if cid and cid in self._by_candidate_id:
            return self._by_candidate_id[cid]
        return ""

    def url_for(self, candidate: dict[str, Any], *, resume_id: str = "") -> str | None:
        if not self.enabled:
            return None
        with self._lock:
            now = time.monotonic()
            if self._loaded_at == 0.0 or (now - self._loaded_at) >= self._ttl:
                self._refresh()
            row_id = self._lookup(candidate, resume_id)
            if not row_id and (time.monotonic() - self._loaded_at) >= self._cooldown:
                self._refresh()
                row_id = self._lookup(candidate, resume_id)
            if not row_id or not self._sheet_id:
                return None
            return build_notable_record_url(self.base_id, self._sheet_id, row_id, self.view_id)
