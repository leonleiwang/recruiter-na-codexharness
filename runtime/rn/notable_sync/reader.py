"""Strictly read-only MySQL reader projecting 3 business tables for DingTalk Notable."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from rn.resume_screening.decision.policy_registry import PolicyRegistry, _normalize_title

SHEET_ORDER = ("岗位表", "候选人表", "简历表")

SHEET_PRIMARY_KEYS: dict[str, str] = {
    "岗位表": "岗位ID",
    "候选人表": "候选人ID",
    "简历表": "简历ID",
}

SHEET_SCHEMAS: dict[str, tuple[str, ...]] = {
    "岗位表": (
        "岗位ID",
        "岗位名称",
        "状态",
        "Policy状态",
        "有效投递人数",
        "最近投递时间",
    ),
    "候选人表": (
        "候选人ID",
        "姓名",
        "手机号",
        "邮箱",
        "投递岗位汇总",
        "简历份数",
        "学历",
        "学校",
        "工作年限",
        "现居地",
        "最近活跃时间",
    ),
    "简历表": (
        "简历ID",
        "候选人ID",
        "姓名",
        "手机号",
        "投递岗位",
        "投递时间",
        "学历",
        "学校",
        "专业",
        "毕业时间",
        "工作年限",
        "当前公司",
        "当前职位",
        "现居地",
        "期望城市",
        "期望薪资",
        "技能标签",
        "工作/项目精简摘要",
    ),
}


def _s(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _fmt_time(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if "." in text:
        text = text.split(".", 1)[0]
    return text.replace("T", " ")


def _display_name(raw_name: Any, cid: Any) -> str:
    text = _s(raw_name)
    if text:
        return text
    return f"匿名候选人（#{cid}）" if cid not in (None, "") else "匿名候选人"


def _loads_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


def _format_skills(raw: Any, limit: int = 12) -> str:
    items: list[str] = []
    for row in _loads_list(raw):
        if isinstance(row, dict):
            val = _s(row.get("skill_name") or row.get("name") or row.get("value"))
        else:
            val = _s(row)
        if val and val not in items:
            items.append(val)
        if len(items) >= limit:
            break
    return "、".join(items)


def _summarize_experiences(job_objs: Any, proj_objs: Any, max_chars: int = 400) -> str:
    parts: list[str] = []
    for row in _loads_list(job_objs)[:3]:
        if not isinstance(row, dict):
            continue
        start = _s(row.get("start") or row.get("start_date"))
        end = _s(row.get("end") or row.get("end_date"))
        span = f"{start}-{end}" if (start or end) else ""
        comp = _s(row.get("company") or row.get("company_name"))
        role = _s(row.get("position") or row.get("title") or row.get("job_title"))
        desc = _s(row.get("description") or row.get("duty") or row.get("summary"))[:70]
        head = " ".join(x for x in (span, comp, role) if x)
        line = f"【工作】{head}" + (f"：{desc}" if desc else "")
        if line != "【工作】":
            parts.append(line)
    for row in _loads_list(proj_objs)[:2]:
        if not isinstance(row, dict):
            continue
        name = _s(row.get("name") or row.get("project_name"))
        role = _s(row.get("role"))
        desc = _s(row.get("description") or row.get("summary"))[:60]
        head = " ".join(x for x in (name, role) if x)
        line = f"【项目】{head}" + (f"：{desc}" if desc else "")
        if line != "【项目】":
            parts.append(line)
    joined = "；".join(parts)
    if len(joined) > max_chars:
        return joined[: max_chars - 3] + "..."
    return joined


def _policy_titles_set(registry: PolicyRegistry | None) -> set[str]:
    if registry is None:
        return set()
    titles: set[str] = set()
    for route in registry.routes():
        for title in route.titles:
            norm = _normalize_title(title)
            if norm:
                titles.add(norm)
    return titles


def _format_position_policy_status(
    position_name: str,
    aliases: Any,
    registry: PolicyRegistry | None,
) -> str:
    if registry is None:
        return "未配置"
    candidates: set[str] = set()
    norm_name = _normalize_title(position_name)
    if norm_name:
        candidates.add(norm_name)
    for alias in _loads_list(aliases):
        norm_a = _normalize_title(alias)
        if norm_a:
            candidates.add(norm_a)
    if not candidates:
        return "未配置"
    for route in registry.routes(include_inactive=True):
        if candidates.intersection(route.titles):
            ver = f" v{route.version}" if route.version is not None else ""
            if route.status == "active":
                return f"已生效({route.policy_id}{ver})"
            if route.status == "auto_active_pending_review":
                return f"自动生效-待抽检({route.policy_id}{ver})"
            if route.status == "pending_blocking_review":
                return f"待确认-有阻塞({route.policy_id})"
            if route.status == "disabled":
                return f"已停用({route.policy_id}{ver})"
            return f"已配置({route.policy_id}{ver})"
    return "未配置"


def project_tables(
    positions: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    resumes: list[dict[str, Any]],
    applications: list[dict[str, Any]],
    *,
    policy_registry: PolicyRegistry | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Deterministically transform raw MySQL SELECT rows into the 3 Notable sheets."""
    pos_name_by_id = {int(p["id"]): _s(p.get("position_name")) for p in positions}

    apps_by_pos: dict[int, list[dict[str, Any]]] = {}
    apps_by_cand: dict[int, list[dict[str, Any]]] = {}
    latest_app_by_resume: dict[int, dict[str, Any]] = {}
    for app in applications:
        pid = int(app["position_id"])
        cid = int(app["candidate_id"])
        rid = int(app["resume_id"])
        apps_by_pos.setdefault(pid, []).append(app)
        apps_by_cand.setdefault(cid, []).append(app)
        prev = latest_app_by_resume.get(rid)
        if prev is None or _fmt_time(app.get("submitted_at")) >= _fmt_time(prev.get("submitted_at")):
            latest_app_by_resume[rid] = app

    latest_resume_by_cand: dict[int, dict[str, Any]] = {}
    resume_count_by_cand: dict[int, int] = {}
    for r in resumes:
        cid = int(r["candidate_id"])
        resume_count_by_cand[cid] = resume_count_by_cand.get(cid, 0) + 1
        prev = latest_resume_by_cand.get(cid)
        if prev is None or _fmt_time(r.get("resume_parse_time")) >= _fmt_time(prev.get("resume_parse_time")):
            latest_resume_by_cand[cid] = r

    pos_rows: list[dict[str, str]] = []
    for p in positions:
        pid = int(p["id"])
        name = _s(p.get("position_name"))
        p_apps = apps_by_pos.get(pid) or []
        latest_sub = max((_fmt_time(a.get("submitted_at")) for a in p_apps), default="")
        pos_rows.append({
            "岗位ID": str(pid),
            "岗位名称": name,
            "状态": _s(p.get("status")),
            "Policy状态": _format_position_policy_status(name, p.get("aliases"), policy_registry),
            "有效投递人数": str(len({int(a["candidate_id"]) for a in p_apps})),
            "最近投递时间": latest_sub,
        })

    cand_rows: list[dict[str, str]] = []
    for c in candidates:
        cid = int(c["id"])
        latest_r = latest_resume_by_cand.get(cid) or {}
        c_apps = apps_by_cand.get(cid) or []
        pos_names = list(dict.fromkeys(
            pos_name_by_id.get(int(a["position_id"]), "")
            for a in c_apps
            if pos_name_by_id.get(int(a["position_id"]), "")
        ))
        cand_rows.append({
            "候选人ID": str(cid),
            "姓名": _display_name(c.get("name") or latest_r.get("name"), cid),
            "手机号": _s(c.get("phone") or latest_r.get("phone")),
            "邮箱": _s(c.get("email") or latest_r.get("email")),
            "投递岗位汇总": "、".join(pos_names),
            "简历份数": str(resume_count_by_cand.get(cid, 0)),
            "学历": _s(latest_r.get("degree")),
            "学校": _s(latest_r.get("college")),
            "工作年限": _s(latest_r.get("work_year")),
            "现居地": _s(latest_r.get("current_city")),
            "最近活跃时间": _fmt_time(c.get("last_seen_at")),
        })

    resume_rows: list[dict[str, str]] = []
    for r in resumes:
        rid = int(r["id"])
        cid = int(r["candidate_id"])
        app = latest_app_by_resume.get(rid) or {}
        pid = app.get("position_id")
        pos_name = pos_name_by_id.get(int(pid), "") if pid is not None else ""
        resume_rows.append({
            "简历ID": str(rid),
            "候选人ID": str(cid),
            "姓名": _display_name(r.get("name"), cid),
            "手机号": _s(r.get("phone")),
            "投递岗位": pos_name,
            "投递时间": _fmt_time(app.get("submitted_at")),
            "学历": _s(r.get("degree")),
            "学校": _s(r.get("college")),
            "专业": _s(r.get("major")),
            "毕业时间": _s(r.get("grad_time")),
            "工作年限": _s(r.get("work_year")),
            "当前公司": _s(r.get("work_company")),
            "当前职位": _s(r.get("work_position")),
            "现居地": _s(r.get("current_city")),
            "期望城市": _s(r.get("expected_city")),
            "期望薪资": _s(r.get("expected_salary")),
            "技能标签": _format_skills(r.get("skills_objs")),
            "工作/项目精简摘要": _summarize_experiences(r.get("job_exp_objs"), r.get("proj_exp_objs")),
        })

    return {
        "岗位表": pos_rows,
        "候选人表": cand_rows,
        "简历表": resume_rows,
    }


class IntakeReadOnlyReader:
    """Strictly SELECT-only reader for the recruiterdev MySQL database."""

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        policy_registry: PolicyRegistry | None = None,
        storage_dir: str | Path | None = None,
    ) -> None:
        self._connect = connection_factory
        self._policy_registry = policy_registry or PolicyRegistry()
        self._storage_dir = Path(storage_dir) if storage_dir else None

    def read_resume_attachments(self) -> dict[str, dict[str, Any]]:
        """Return {resume_id: {file_path, file_name, mime_type}} for readable resume blobs."""
        if not self._storage_dir:
            return {}
        root = self._storage_dir.resolve()
        if not root.is_dir():
            return {}

        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT r.id AS resume_id, f.storage_key, f.original_filename, f.mime_type, f.file_sha256 "
                    "FROM candidate_resume r "
                    "LEFT JOIN applications a ON a.resume_id = r.id AND a.status = 'RECORDED' "
                    "LEFT JOIN mail_attachments f "
                    "  ON (f.resume_id = r.id OR f.application_id = a.id) "
                    " AND f.storage_status = 'AVAILABLE' "
                    "WHERE r.quality_status IN ('VALID', 'TEXT_ONLY') "
                    "ORDER BY r.id, f.is_primary DESC, f.id DESC"
                )
                rows = list(cur.fetchall())
        finally:
            conn.close()

        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            rid = str(row.get("resume_id") or "").strip()
            if not rid or rid in out:
                continue
            storage_key = str(row.get("storage_key") or "").strip()
            if not storage_key:
                continue
            try:
                candidate = (root / storage_key).resolve()
                candidate.relative_to(root)
            except (ValueError, OSError):
                continue
            if not candidate.is_file():
                continue
            orig_name = str(row.get("original_filename") or "").strip()
            out[rid] = {
                "file_path": candidate,
                "file_sha256": str(row.get("file_sha256") or "").strip().lower(),
                "file_name": orig_name or f"resume_{rid}.pdf",
                "mime_type": str(row.get("mime_type") or "").strip(),
            }
        return out

    def read_all(self) -> dict[str, list[dict[str, str]]]:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, position_name, aliases, status, updated_at "
                    "FROM positions ORDER BY id"
                )
                positions = list(cur.fetchall())

                cur.execute(
                    "SELECT id, name, phone, email, identity_status, first_seen_at, last_seen_at "
                    "FROM candidates ORDER BY id"
                )
                candidates = list(cur.fetchall())

                cur.execute(
                    "SELECT id, candidate_id, name, phone, email, quality_status, degree, college, major, "
                    "grad_time, work_year, work_company, work_position, current_city, expected_city, "
                    "expected_salary, skills_objs, job_exp_objs, proj_exp_objs, resume_parse_time "
                    "FROM candidate_resume WHERE quality_status IN ('VALID', 'TEXT_ONLY') ORDER BY id"
                )
                resumes = list(cur.fetchall())

                cur.execute(
                    "SELECT a.id, a.position_id, r.candidate_id, a.resume_id, a.submitted_at "
                    "FROM applications a JOIN candidate_resume r ON r.id=a.resume_id "
                    "WHERE a.status='RECORDED' ORDER BY a.id"
                )
                applications = list(cur.fetchall())
        finally:
            conn.close()

        return project_tables(
            positions,
            candidates,
            resumes,
            applications,
            policy_registry=self._policy_registry,
        )
