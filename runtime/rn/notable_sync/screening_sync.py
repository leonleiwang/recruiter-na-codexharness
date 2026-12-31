"""Write complete screening recommendation results to DingTalk Notable."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re
import sys
import threading
from typing import Any, Callable

from rn.hiring_workflow_v5 import _hard_condition_line
from rn.resume_screening.decision.tiering import TIER_BADGES

SCREENING_RESULT_SHEET_NAME = "筛选推荐结果表"
SCREENING_RESULT_SHEET_PREFIX = "筛选结果-"
_SHEET_NAME_MAX_LEN = 40
_SHEET_NAME_FORBIDDEN_RE = re.compile(r'[\\/?*\[\]:\r\n\t]+')
_MAX_FIELD_NAME_LEN = 28
_FIELD_NAME_FORBIDDEN_RE = re.compile(r"[\r\n\t]+")
SCREENING_RESULT_PREFIX_COLUMNS = (
    "需求编号",
    "筛选时间",
    "岗位名称",
    "发起人",
    "推荐顺序",
    "推荐结论",
    "候选人姓名",
    "简历ID",
    "基础背景",
    "硬门槛情况",
    "硬门槛简历引文",
    "判据匹配概览",
)
SCREENING_RESULT_SUFFIX_COLUMNS = (
    ("面试重点", "text"),
    ("未通过原因", "text"),
    ("简历表链接", "url"),
)
RESUME_LINK_COLUMN = "简历表链接"

_SHANGHAI = timezone(timedelta(hours=8))
_MAX_CELL_LEN = 2500


def _renderer_helpers():
    from rn.agent.renderer import (
        _merge_interview_focus,
        clean_display_text,
        display_candidate_name,
    )
    return _merge_interview_focus, clean_display_text, display_candidate_name


def _clip_cell(text: str, limit: int = _MAX_CELL_LEN) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: max(1, limit - 1)].rstrip() + "…"


def _format_background(item: dict[str, Any]) -> str:
    _, clean_display_text, _ = _renderer_helpers()
    summary = item.get("summary") or item.get("candidate_summary") or {}
    if not isinstance(summary, dict):
        return ""
    parts: list[str] = []
    for key in (
        "current_position",
        "education",
        "degree",
        "school",
        "college",
        "major",
        "total_work_years",
        "work_years",
        "work_year",
        "location",
        "current_city",
        "city",
    ):
        raw = summary.get(key)
        if key == "total_work_years":
            if raw in (None, "", 0, "0"):
                continue
            if isinstance(raw, float) and raw.is_integer():
                raw_text = str(int(raw))
            else:
                raw_text = str(raw).strip()
            if not raw_text:
                continue
            val = clean_display_text(raw_text if "年" in raw_text else f"{raw_text}年经验")
        else:
            val = clean_display_text(raw or "")
        if val and val not in parts:
            parts.append(val)
    return " | ".join(parts)


def _format_fail_reasons(item: dict[str, Any]) -> str:
    _, clean_display_text, _ = _renderer_helpers()
    lines: list[str] = []
    for raw in (item.get("fail_reasons") or []):
        if isinstance(raw, dict):
            crit = clean_display_text(raw.get("criterion") or raw.get("item") or "")
            detail = clean_display_text(raw.get("reason") or raw.get("detail") or raw.get("evidence") or "")
            line = f"{crit}：{detail}" if crit and detail else (crit or detail)
        else:
            line = clean_display_text(raw)
        if line:
            lines.append(line)
    for raw in (item.get("veto_items") or []):
        if isinstance(raw, dict):
            crit = clean_display_text(raw.get("criterion") or raw.get("item") or "")
            detail = clean_display_text(raw.get("reason") or raw.get("detail") or "")
            line = f"一票否决·{crit}：{detail}" if crit and detail else (crit or detail)
        else:
            line = clean_display_text(raw)
        if line and line not in lines:
            lines.append(line)
    return _clip_cell("\n".join(lines))


def _format_low_match_reason(item: dict[str, Any]) -> str:
    mismatch = int(item.get("confirmed_must_mismatch_count") or 0)
    unconf_hard = int(item.get("unconfirmed_hard_filter_count") or 0)
    matched = int(item.get("matched_tag_count") or 0)
    applicable = int(item.get("applicable_tag_count") or 0)
    ratio = f"（{matched}/{applicable}）" if applicable > 0 else ""
    if mismatch >= 2:
        return f"多项核心要求不符（{mismatch}项）"
    if unconf_hard >= 1 or mismatch == 1:
        return f"存在要求差距/待核实且核心匹配偏低{ratio}"
    return f"核心要求匹配度偏低{ratio}"


def _format_tag_overview(item: dict[str, Any]) -> str:
    applicable = int(item.get("applicable_tag_count") or 0)
    if applicable <= 0:
        return ""
    matched = int(item.get("matched_tag_count") or 0)
    return f"{matched}/{applicable}"


def _format_hard_conditions(item: dict[str, Any], *, rejected: bool = False) -> str:
    _, clean_display_text, _ = _renderer_helpers()
    hard_summary = item.get("hard_check_summary") or {}
    items = hard_summary.get("items") or []
    if items:
        lines: list[str] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            label = clean_display_text(entry.get("name") or entry.get("label") or entry.get("criterion_id") or "")
            status = str(entry.get("status") or "unknown").strip()
            if not label:
                continue
            if status in {"pass", "satisfied"}:
                lines.append(f"· {label} ✅")
            elif status in {"fail", "not_satisfied"}:
                lines.append(f"· {label} ❌")
            else:
                lines.append(f"· {label} ⚠️（待核实）")
        if lines:
            return _clip_cell("\n".join(lines))
    line = clean_display_text(_hard_condition_line(hard_summary) or "")
    line = line.replace("**硬性条件：**", "").strip()
    if line:
        return _clip_cell(line)
    if rejected:
        return _format_fail_reasons(item)
    return ""


def _format_hard_evidence(item: dict[str, Any]) -> str:
    _, clean_display_text, _ = _renderer_helpers()
    hard_summary = item.get("hard_check_summary") or {}
    lines: list[str] = []
    for entry in (hard_summary.get("items") or []):
        if not isinstance(entry, dict):
            continue
        label = clean_display_text(entry.get("name") or entry.get("label") or entry.get("criterion_id") or "")
        ev = clean_display_text(entry.get("evidence") or "")
        reason = clean_display_text(entry.get("reason") or "")
        if not label:
            continue
        if ev:
            lines.append(f"{label}：{ev}")
        elif reason:
            lines.append(f"{label}（{reason}）")
    if not lines and (item.get("fail_reasons") or []):
        for raw in (item.get("fail_reasons") or []):
            if isinstance(raw, dict):
                label = clean_display_text(raw.get("criterion") or raw.get("item") or "")
                ev = clean_display_text(raw.get("evidence") or raw.get("reason") or "")
                if label and ev:
                    lines.append(f"{label}：{ev}")
    return _clip_cell("\n".join(lines))


def _format_criterion_cell(entry: dict[str, Any]) -> str:
    _, clean_display_text, _ = _renderer_helpers()
    status = str(entry.get("status") or "unknown").strip()
    if status == "matched":
        head = "✅ 满足"
    elif status == "partial":
        head = "⚠️ 部分匹配"
    elif status == "not_satisfied":
        head = "❌ 不满足"
    else:
        head = "❓ 简历未提及"
    ev = clean_display_text(entry.get("evidence") or "")
    reason = clean_display_text(entry.get("reason") or "")
    if ev:
        return _clip_cell(f"{head}\n引文：{ev}")
    if reason:
        return _clip_cell(f"{head}\n说明：{reason}")
    return head


def _normalize_criterion_column_name(raw_name: str, used: set[str]) -> str:
    _, clean_display_text, _ = _renderer_helpers()
    cleaned = _FIELD_NAME_FORBIDDEN_RE.sub(" ", clean_display_text(raw_name)).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= _MAX_FIELD_NAME_LEN:
        base = cleaned
        truncated = False
    else:
        base = cleaned[: max(1, _MAX_FIELD_NAME_LEN - 1)].rstrip() + "…"
        truncated = True
    if not base:
        base = cleaned[:_MAX_FIELD_NAME_LEN]
    if base not in used:
        return base
    for idx in range(2, 100):
        suffix = f"({idx})"
        if truncated:
            head_limit = max(1, _MAX_FIELD_NAME_LEN - len(suffix) - 1)
            candidate = cleaned[:head_limit].rstrip() + "…" + suffix
        else:
            candidate = base[: max(1, _MAX_FIELD_NAME_LEN - len(suffix))].rstrip() + suffix
        if candidate not in used:
            return candidate
    return base


def build_criterion_column_map(result: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """Collect ordered unique bounded criterion column names and raw->column mapping."""
    _, clean_display_text, _ = _renderer_helpers()
    used: set[str] = set(SCREENING_RESULT_PREFIX_COLUMNS)
    used.update(col for col, _ in SCREENING_RESULT_SUFFIX_COLUMNS)
    name_map: dict[str, str] = {}
    columns: list[str] = []
    for bucket in (result.get("recommendations") or [], result.get("rejected_candidates") or []):
        for item in bucket:
            if not isinstance(item, dict):
                continue
            for entry in (item.get("tag_statuses") or []):
                if not isinstance(entry, dict):
                    continue
                raw_name = clean_display_text(entry.get("name") or "")
                if not raw_name or raw_name in name_map:
                    continue
                col_name = _normalize_criterion_column_name(raw_name, used)
                if not col_name:
                    continue
                used.add(col_name)
                name_map[raw_name] = col_name
                columns.append(col_name)
    return columns, name_map


def collect_criterion_columns(result: dict[str, Any]) -> list[str]:
    """Collect ordered unique criterion column names across all evaluated candidates."""
    columns, _ = build_criterion_column_map(result)
    return columns


def _build_record_fields(
    *,
    request: dict[str, Any],
    item: dict[str, Any],
    order_label: str,
    conclusion: str,
    screened_at: str,
    criterion_columns: list[str],
    criterion_column_map: dict[str, str] | None = None,
    rejected: bool = False,
    notable_links: Any | None = None,
) -> dict[str, Any]:
    _merge_interview_focus, clean_display_text, display_candidate_name = _renderer_helpers()
    req_id = str(request.get("request_id") or "")
    position_title = clean_display_text(request.get("position_title") or "")
    owner = str(request.get("owner_staff_id") or "")
    resume_id = str(item.get("resume_id") or "")
    fail_text = (
        _format_fail_reasons(item)
        if rejected
        else (
            _format_low_match_reason(item)
            if str(item.get("final_tier") or "").upper() == "LOW"
            else ""
        )
    )
    interview_lines = _merge_interview_focus(
        item.get("needs_verification") or [],
        item.get("interview_focus") or [],
        limit=5,
    )

    tag_map: dict[str, dict[str, Any]] = {}
    col_map = criterion_column_map or {}
    for entry in (item.get("tag_statuses") or []):
        if not isinstance(entry, dict):
            continue
        raw_name = clean_display_text(entry.get("name") or "")
        col_name = col_map.get(raw_name, raw_name)
        if col_name and col_name not in tag_map:
            tag_map[col_name] = entry

    fields: dict[str, Any] = {
        "需求编号": req_id,
        "筛选时间": screened_at,
        "岗位名称": position_title,
        "发起人": owner,
        "推荐顺序": order_label,
        "推荐结论": conclusion,
        "候选人姓名": display_candidate_name(item),
        "简历ID": resume_id,
        "基础背景": _format_background(item),
        "硬门槛情况": _format_hard_conditions(item, rejected=rejected),
        "硬门槛简历引文": _format_hard_evidence(item),
        "判据匹配概览": _format_tag_overview(item),
    }
    for col in criterion_columns:
        entry = tag_map.get(col)
        fields[col] = _format_criterion_cell(entry) if entry is not None else ""
    fields["面试重点"] = _clip_cell("\n".join(interview_lines))
    fields["未通过原因"] = fail_text

    if notable_links is not None and getattr(notable_links, "enabled", False):
        link_url = str(notable_links.url_for(item) or "").strip()
        if link_url:
            fields[RESUME_LINK_COLUMN] = {"link": link_url, "text": "查看简历"}
    return fields


def build_screening_result_records(
    request: dict[str, Any],
    result: dict[str, Any],
    *,
    screened_at: str | None = None,
    notable_links: Any | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Convert one completed screening result into ordered columns and Notable rows."""
    ts = screened_at or datetime.now(_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    criterion_columns, criterion_column_map = build_criterion_column_map(result)
    recs = list(result.get("recommendations") or [])
    has_tiers = any(
        str(item.get("final_tier") or "").strip().upper() in {"T1", "T2", "T3", "LOW"}
        for item in recs
        if isinstance(item, dict)
    )
    if has_tiers:
        _tier_rank = {"T1": 0, "T2": 1, "T3": 1, "LOW": 2}
        recs.sort(
            key=lambda item: (
                _tier_rank.get(str((item or {}).get("final_tier") or "T2").strip().upper(), 3),
                0
                if (
                    str((item or {}).get("final_tier") or "").strip().upper() in {"T2", "T3"}
                    and str((item or {}).get("tier_highlight") or "").strip()
                )
                else 1,
            )
        )
    records: list[dict[str, Any]] = []
    for idx, item in enumerate(recs, 1):
        tier = str(item.get("final_tier") or "").strip().upper()
        if tier in TIER_BADGES:
            conclusion = TIER_BADGES[tier]
        else:
            readiness = str(item.get("readiness") or "ready")
            conclusion = "✅ 直接推荐" if readiness == "ready" else "⚠️ 待核实推荐"
        order_label = str(idx) if has_tiers else str(item.get("recommendation_order") or idx)
        records.append(
            _build_record_fields(
                request=request,
                item=item,
                order_label=order_label,
                conclusion=conclusion,
                screened_at=ts,
                criterion_columns=criterion_columns,
                criterion_column_map=criterion_column_map,
                rejected=False,
                notable_links=notable_links,
            )
        )
    for idx, item in enumerate(result.get("rejected_candidates") or [], 1):
        records.append(
            _build_record_fields(
                request=request,
                item=item,
                order_label=f"未通过-{idx}",
                conclusion="❌ 暂不推荐",
                screened_at=ts,
                criterion_columns=criterion_columns,
                criterion_column_map=criterion_column_map,
                rejected=True,
                notable_links=notable_links,
            )
        )
    return criterion_columns, records


def resolve_screening_sheet_name(
    request: dict[str, Any],
    *,
    fallback: str = SCREENING_RESULT_SHEET_NAME,
    prefix: str = SCREENING_RESULT_SHEET_PREFIX,
) -> str:
    """Derive a safe, deterministic per-position Notable sheet name."""
    _, clean_display_text, _ = _renderer_helpers()
    raw_title = str((request or {}).get("position_title") or "").strip()
    title = clean_display_text(raw_title)
    title = _SHEET_NAME_FORBIDDEN_RE.sub("-", title)
    title = re.sub(r"\s+", " ", title)
    title = re.sub(r"-{2,}", "-", title)
    title = title.strip(" -")
    if not title:
        return str(fallback or SCREENING_RESULT_SHEET_NAME).strip()
    full_name = f"{prefix}{title}"
    if len(full_name) > _SHEET_NAME_MAX_LEN:
        allowed_title_len = max(1, _SHEET_NAME_MAX_LEN - len(prefix))
        trimmed = title[:allowed_title_len].rstrip(" -")
        if not trimmed:
            return str(fallback or SCREENING_RESULT_SHEET_NAME).strip()
        full_name = f"{prefix}{trimmed}"
    return full_name


class ScreeningNotableWriter:
    """Write complete screening results to a per-position sheet, overwriting prior rows."""

    def __init__(
        self,
        base_id: str,
        *,
        sheet_name: str = SCREENING_RESULT_SHEET_NAME,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.base_id = str(base_id or "").strip()
        self.sheet_name = str(sheet_name or SCREENING_RESULT_SHEET_NAME).strip()
        self._client_factory = client_factory
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.base_id and self._client_factory is not None)

    @classmethod
    def from_env(cls) -> ScreeningNotableWriter:
        base_id = (os.environ.get("DINGTALK_NOTABLE_BASE_ID") or "").strip()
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
        return cls(base_id, client_factory=client_factory)

    def _desired_field_defs(self, criterion_columns: list[str]) -> list[tuple[str, str]]:
        defs = [(col, "text") for col in SCREENING_RESULT_PREFIX_COLUMNS]
        defs.extend((col, "text") for col in criterion_columns)
        defs.extend(SCREENING_RESULT_SUFFIX_COLUMNS)
        return defs

    def _ensure_sheet_and_fields(
        self,
        client: Any,
        sheet_name: str,
        criterion_columns: list[str],
    ) -> tuple[str, str, bool]:
        desired = self._desired_field_defs(criterion_columns)
        sheets = client.list_sheets()
        target = next(
            (s for s in sheets if str(s.get("name") or "").strip() == sheet_name),
            None,
        )
        if target is None:
            text_defs = [
                {"name": col, "type": "text", "property": {}}
                for col, ftype in desired
                if col != RESUME_LINK_COLUMN
            ]
            created = client.create_sheet(sheet_name, text_defs)
            sheet_id = str(created.get("id") or created.get("sheetId") or "").strip()
            if not sheet_id:
                sheets = client.list_sheets()
                target = next(
                    (s for s in sheets if str(s.get("name") or "").strip() == sheet_name),
                    None,
                )
                sheet_id = str((target or {}).get("id") or "").strip()
            if not sheet_id:
                raise RuntimeError(f"NOTABLE_SHEET_ID_MISSING:{sheet_name}")
            link_type = "url"
            try:
                client.create_field(sheet_id, RESUME_LINK_COLUMN, field_type="url")
            except Exception as exc:
                print(
                    f"[notable-screening-sync] url_field_fallback err={type(exc).__name__}:{exc}",
                    file=sys.stderr,
                    flush=True,
                )
                client.create_field(sheet_id, RESUME_LINK_COLUMN, field_type="text")
                link_type = "text"
            return sheet_id, link_type, False

        sheet_id = str(target.get("id") or "").strip()
        field_list = list(client.list_fields(sheet_id))
        primary_field_name = str(field_list[0].get("name") or "").strip() if field_list else ""
        field_types: dict[str, str] = {}
        field_ids: dict[str, str] = {}
        remaining_order: list[str] = []
        for f in field_list:
            fname = str(f.get("name") or "").strip()
            if not fname:
                continue
            field_types[fname] = str(f.get("type") or "text").strip().lower()
            fid = str(f.get("id") or "").strip()
            if fid:
                field_ids[fname] = fid
            remaining_order.append(fname)

        desired_set = {col for col, _ in desired}
        prefix_set = set(SCREENING_RESULT_PREFIX_COLUMNS)
        suffix_names = [col for col, _ in SCREENING_RESULT_SUFFIX_COLUMNS]
        suffix_set = set(suffix_names)
        has_delete_field = callable(getattr(client, "delete_field", None))

        if has_delete_field:
            for fname in list(remaining_order):
                if fname in desired_set or fname in prefix_set or fname == primary_field_name:
                    continue
                fid = field_ids.get(fname)
                if not fid:
                    continue
                try:
                    client.delete_field(sheet_id, fid)
                except Exception as exc:
                    print(
                        f"[notable-screening-sync] delete_field_skipped col={fname} err={type(exc).__name__}:{exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                field_types.pop(fname, None)
                remaining_order = [name for name in remaining_order if name != fname]

        missing_non_suffix = [col for col, _ in desired if col not in suffix_set and col not in field_types]
        suffix_positions = [idx for idx, name in enumerate(remaining_order) if name in suffix_set]
        non_suffix_positions = [idx for idx, name in enumerate(remaining_order) if name not in suffix_set]
        suffix_before_non_suffix = bool(
            suffix_positions and non_suffix_positions and min(suffix_positions) < max(non_suffix_positions)
        )
        existing_suffix_order = [name for name in remaining_order if name in suffix_set]
        expected_suffix_order = [name for name in suffix_names if name in field_types]
        need_suffix_reset = bool(suffix_positions) and (
            bool(missing_non_suffix)
            or suffix_before_non_suffix
            or existing_suffix_order != expected_suffix_order
        )
        if has_delete_field and need_suffix_reset:
            for sname in suffix_names:
                if sname not in field_types or sname == primary_field_name:
                    continue
                fid = field_ids.get(sname)
                if not fid:
                    continue
                try:
                    client.delete_field(sheet_id, fid)
                except Exception as exc:
                    print(
                        f"[notable-screening-sync] delete_field_skipped col={sname} err={type(exc).__name__}:{exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                field_types.pop(sname, None)

        for col, ftype in desired:
            if col not in field_types:
                if col == RESUME_LINK_COLUMN and ftype == "url":
                    try:
                        client.create_field(sheet_id, col, field_type="url")
                        field_types[col] = "url"
                    except Exception as exc:
                        print(
                            f"[notable-screening-sync] url_field_fallback err={type(exc).__name__}:{exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                        client.create_field(sheet_id, col, field_type="text")
                        field_types[col] = "text"
                else:
                    client.create_field(sheet_id, col, field_type=ftype)
                    field_types[col] = ftype
        return sheet_id, field_types.get(RESUME_LINK_COLUMN, "text"), True

    @staticmethod
    def _coerce_link_records(records: list[dict[str, Any]], *, as_text: bool) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in records:
            copied = dict(row)
            val = copied.get(RESUME_LINK_COLUMN)
            if isinstance(val, dict) and as_text:
                link = str(val.get("link") or "").strip()
                if link:
                    copied[RESUME_LINK_COLUMN] = link
                else:
                    copied.pop(RESUME_LINK_COLUMN, None)
            out.append({"fields": copied})
        return out

    def write_screening_result(
        self,
        request: dict[str, Any],
        result: dict[str, Any],
        *,
        notable_links: Any | None = None,
    ) -> dict[str, Any]:
        sheet_name = resolve_screening_sheet_name(request, fallback=self.sheet_name)
        if not self.enabled or self._client_factory is None:
            return {"written": 0, "deleted": 0, "sheet_name": sheet_name, "sheet_id": ""}
        criterion_columns, records = build_screening_result_records(
            request, result, notable_links=notable_links
        )
        if not records:
            return {"written": 0, "deleted": 0, "sheet_name": sheet_name, "sheet_id": ""}
        with self._lock:
            client = self._client_factory()
            sheet_id, link_type, sheet_existed = self._ensure_sheet_and_fields(
                client, sheet_name, criterion_columns
            )
            existing_ids: list[str] = []
            if sheet_existed:
                existing_rows = client.list_all_records(sheet_id)
                existing_ids = [
                    str(row.get("id") or "").strip()
                    for row in existing_rows
                    if isinstance(row, dict) and str(row.get("id") or "").strip()
                ]
            if link_type in {"url", "link"}:
                try:
                    written = client.create_records(sheet_id, self._coerce_link_records(records, as_text=False))
                except Exception as exc:
                    print(
                        f"[notable-screening-sync] url_cell_fallback err={type(exc).__name__}:{exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    written = client.create_records(sheet_id, self._coerce_link_records(records, as_text=True))
            else:
                written = client.create_records(sheet_id, self._coerce_link_records(records, as_text=True))
            deleted = client.delete_records(sheet_id, existing_ids) if existing_ids else 0
        return {
            "written": int(written),
            "deleted": int(deleted),
            "sheet_name": sheet_name,
            "sheet_id": sheet_id,
        }
