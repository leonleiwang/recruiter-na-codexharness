"""Deterministic decision & presentation adapter for Policy Evidence reports."""
from __future__ import annotations

import re
from typing import Any

from match.policy_evidence.contracts import PolicyEvidenceError, validate_opaque_id
from match.policy_evidence.redactor import redact_text
from match.policy_evidence.reviewer import make_document_input

_EMPTY_MARKERS = {"", "没有", "无", "暂无", "无额外要求", "没有额外要求", "none", "n/a", "na"}
_COUNTED_DIMENSIONS = {"capability", "experience"}
_NON_HARD_COUNTED_DIMENSIONS = {"qualification", "other"}


def _split_explicit_requirements(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(x).strip() for x in value]
    else:
        text = str(value).strip()
        if text.casefold() in _EMPTY_MARKERS:
            return []
        raw = [x.strip() for x in re.split(r"[\n；;]+", text)]
    out: list[str] = []
    for item in raw:
        if item.casefold() in _EMPTY_MARKERS:
            continue
        if item and item not in out:
            out.append(item)
    return out


def _synthesize_resume_text(resume: dict[str, Any], facts: dict[str, Any]) -> str:
    lines: list[str] = []
    if facts.get("degree"):
        lines.append(f"学历：{facts['degree']}")
    edu = facts.get("education") or {}
    if isinstance(edu, dict):
        parts = [str(edu.get(k) or "").strip() for k in ("school", "major", "degree", "level") if edu.get(k)]
        if parts:
            lines.append("教育背景：" + " ".join(parts))
    if facts.get("location"):
        lines.append(f"现居地：{facts['location']}")
    if facts.get("expected_location"):
        lines.append(f"期望工作地点：{facts['expected_location']}")
    if facts.get("total_work_years") not in (None, ""):
        lines.append(f"工作年限：{facts['total_work_years']}年")
    for key, label in (("work_experiences", "工作经历"), ("projects", "项目经历"), ("certifications", "证书"), ("skills", "技能")):
        val = facts.get(key) or resume.get(key)
        if isinstance(val, list) and val:
            rendered = []
            for item in val:
                if isinstance(item, dict):
                    rendered.append(" ".join(str(v) for v in item.values() if v))
                else:
                    rendered.append(str(item))
            if rendered:
                lines.append(f"{label}：" + "；".join(rendered))
    return "\n".join(lines).strip() or f"候选人：{facts.get('candidate_id') or '未知'}"


def build_document_input_from_resume(
    resume: dict[str, Any],
    facts: dict[str, Any],
    *,
    authorized_for_network: bool = True,
) -> dict[str, Any]:
    raw_text = str(facts.get("raw_text") or resume.get("raw_text") or "").strip()
    if not raw_text:
        raw_text = _synthesize_resume_text(resume, facts)
    redacted = redact_text(raw_text)
    raw_cid = str(facts.get("candidate_id") or resume.get("candidate_id") or "CAND-UNKNOWN")
    try:
        doc_id = validate_opaque_id(raw_cid, "document_id")
    except PolicyEvidenceError:
        cleaned = re.sub(r"[^A-Za-z0-9_-]", "", raw_cid) or "CAND"
        doc_id = f"DOC-{cleaned}"
    return make_document_input(
        redacted["redacted_text"],
        kind="text",
        document_id=doc_id,
        redacted=True,
        authorized_for_analysis=True,
        authorized_for_network=authorized_for_network,
    )


def _first_quote(row: dict[str, Any]) -> str:
    ev = row.get("evidence") or []
    if ev and isinstance(ev[0], dict):
        src_ref = ev[0].get("source_ref")
        raw = ""
        if isinstance(src_ref, dict):
            raw = str(src_ref.get("quote") or "")
        if not raw:
            raw = str(ev[0].get("quote") or ev[0].get("text") or "")
        cleaned = re.sub(r"\s+", " ", raw).strip()
        if len(cleaned) > 80:
            return cleaned[:77] + "..."
        return cleaned
    return ""


def _join_quotes(row: dict[str, Any], *, limit: int = 3, max_item_chars: int = 80) -> str:
    """Join up to `limit` distinct non-empty evidence quotes so multi-line facts (e.g. degree + major) are preserved."""
    parts: list[str] = []
    for item in row.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        src_ref = item.get("source_ref")
        raw = ""
        if isinstance(src_ref, dict):
            raw = str(src_ref.get("quote") or "")
        if not raw:
            raw = str(item.get("quote") or item.get("text") or "")
        cleaned = re.sub(r"\s+", " ", raw).strip()
        if not cleaned:
            continue
        if len(cleaned) > max_item_chars:
            cleaned = cleaned[: max_item_chars - 3] + "..."
        if cleaned not in parts:
            parts.append(cleaned)
        if len(parts) >= limit:
            break
    return "；".join(parts)


def _criterion_status(row: dict[str, Any]) -> tuple[str, str]:
    return str(row.get("criterion_result") or "unknown"), str(row.get("evidence_status") or "none")


def _is_confirmed_contradiction(row: dict[str, Any]) -> bool:
    res, ev_status = _criterion_status(row)
    return res == "not_satisfied" and ev_status == "confirmed"


def _is_confirmed_satisfied(row: dict[str, Any]) -> bool:
    res, ev_status = _criterion_status(row)
    return res == "satisfied" and ev_status == "confirmed"


def _is_positive_partial(row: dict[str, Any]) -> bool:
    """Return True only for positive partial support (never negative/contradictory partial)."""
    res, ev_status = _criterion_status(row)
    if ev_status != "partial":
        return False
    if res == "satisfied":
        return True
    if res != "unknown":
        return False
    ev_items = [ev for ev in (row.get("evidence") or []) if isinstance(ev, dict)]
    if not ev_items:
        return False
    positive_relations = {"direct", "partial", "related"}
    has_positive = False
    for ev in ev_items:
        rel = str(ev.get("relation") or "").strip().casefold()
        if rel == "contradictory":
            return False
        if rel in positive_relations:
            has_positive = True
        elif not rel:
            src_ref = ev.get("source_ref") if isinstance(ev.get("source_ref"), dict) else {}
            quote = str(src_ref.get("quote") or ev.get("quote") or ev.get("text") or "").strip()
            if quote and str(ev.get("grounding_status") or "").strip().casefold() != "failed":
                has_positive = True
    return has_positive


def decide_from_policy_report(
    policy_snapshot: dict[str, Any],
    report: dict[str, Any],
    facts: dict[str, Any],
    *,
    request: dict[str, Any],
) -> dict[str, Any]:
    report_status = str(report.get("status") or "")
    if report_status in {"failed", "invalid_input"}:
        errors = report.get("errors") or []
        detail = ",".join(str(e.get("code") or e.get("message") or "") for e in errors) or report_status
        raise RuntimeError(f"POLICY_EVIDENCE_REVIEW_{report_status.upper()}:{detail}")

    criteria_defs = {str(c["criterion_id"]): c for c in (policy_snapshot.get("criteria") or [])}
    hard_ids = set(policy_snapshot.get("hard_filter_ids") or [])
    red_ids = set(policy_snapshot.get("red_line_ids") or [])
    groups = {str(g["group_id"]): g for g in (policy_snapshot.get("groups") or [])}
    assessments = {str(a["criterion_id"]): a for a in (report.get("assessments") or [])}

    # Evaluate OR / AND group veto semantics for hard_filter criteria.
    or_groups: dict[str, list[str]] = {}
    for gid, group in groups.items():
        if group.get("operator") == "or":
            members = [str(cid) for cid in (group.get("criterion_ids") or []) if cid in hard_ids]
            if len(members) >= 2:
                or_groups[gid] = members

    or_group_failed: dict[str, bool] = {}
    or_group_satisfied: dict[str, bool] = {}
    for gid, members in or_groups.items():
        or_group_failed[gid] = all(
            (cid in assessments and _is_confirmed_contradiction(assessments[cid]))
            for cid in members
        )
        or_group_satisfied[gid] = any(
            (cid in assessments and _is_confirmed_satisfied(assessments[cid]))
            for cid in members
        )

    or_member_ids = {cid for members in or_groups.values() for cid in members}
    unconfirmed_hard_filter_count = sum(
        1 for cid in hard_ids
        if cid not in or_member_ids and cid not in red_ids and not _is_confirmed_satisfied(assessments.get(cid) or {})
    ) + sum(
        1 for gid in or_groups
        if not or_group_satisfied.get(gid, False)
    )

    fail_reasons: list[dict[str, Any]] = []
    veto_items: list[dict[str, Any]] = []
    needs_verification: list[dict[str, Any]] = []
    substantive_needs_verification: list[dict[str, Any]] = []
    routine_verification_notes: list[dict[str, Any]] = []
    interview_focus: list[dict[str, Any]] = []
    preference_signals: list[dict[str, Any]] = []
    recommendation_reasons: list[str] = []
    hard_items: list[dict[str, Any]] = []

    matched_tag_names: list[str] = []
    tag_statuses: list[dict[str, str]] = []
    applicable_tag_count = 0
    confirmed_resume_evidence_count = 0
    confirmed_must_mismatch_count = 0
    confirmed_core_capability_count = 0
    positive_partial_must_count = 0

    for cid, cdef in criteria_defs.items():
        row = assessments.get(cid) or {}
        name = str(cdef.get("name") or cid)
        dimension = str(cdef.get("dimension") or "")
        level = str(cdef.get("level") or "must")
        methods = list(cdef.get("verification_methods") or [])
        channel_status = row.get("channel_status") or {}
        res, ev_status = _criterion_status(row)
        quote = _first_quote(row)
        reason = str(row.get("reasoning_summary") or row.get("uncertainty_reason") or "").strip()

        is_hard = cid in hard_ids
        is_red = cid in red_ids
        gid = cdef.get("group_id")

        # 1. Red-line prohibited fact handling
        if is_red:
            red_state = str(row.get("red_line_state") or "unconfirmed")
            if red_state == "fact_supported":
                fail_quote = _join_quotes(row, limit=3) or quote
                fail_reasons.append({"criterion": name, "evidence": fail_quote, "reason": reason, "rule": "prohibited_fact_supported"})
                hard_items.append({"criterion_id": cid, "name": name, "status": "fail", "reason": reason, "evidence": fail_quote})
            elif red_state == "fact_contradicted":
                hard_items.append({"criterion_id": cid, "name": name, "status": "pass", "reason": "", "evidence": quote})
            else:
                note = {"item": name, "reason": reason or "禁止情形无法从简历确认"}
                needs_verification.append(note)
                routine_verification_notes.append(note)
                hard_items.append({"criterion_id": cid, "name": name, "status": "unknown", "reason": reason, "evidence": quote})
            continue

        # 2. Hard-filter handling (respecting OR-group semantics)
        if is_hard:
            in_or_group = bool(gid and gid in or_groups)
            if _is_confirmed_contradiction(row):
                if not in_or_group or or_group_failed.get(str(gid), False):
                    fail_quote = _join_quotes(row, limit=3) or quote
                    fail_reasons.append({"criterion": name, "evidence": fail_quote, "reason": reason, "rule": "hard_filter_confirmed_not_satisfied"})
                    hard_items.append({"criterion_id": cid, "name": name, "status": "fail", "reason": reason, "evidence": fail_quote})
                else:
                    hard_items.append({"criterion_id": cid, "name": name, "status": "unknown", "reason": "备选组内存在其他可满足条件", "evidence": quote})
            elif _is_confirmed_satisfied(row):
                hard_items.append({"criterion_id": cid, "name": name, "status": "pass", "reason": "", "evidence": quote})
            elif in_or_group and or_group_satisfied.get(str(gid), False):
                hard_items.append({"criterion_id": cid, "name": name, "status": "pass", "reason": "备选组内已满足其他条件", "evidence": quote})
            else:
                note = {"item": name, "reason": reason or f"{name}需进一步确认"}
                needs_verification.append(note)
                substantive_needs_verification.append(note)
                hard_items.append({"criterion_id": cid, "name": name, "status": "unknown", "reason": reason, "evidence": quote})

        # 3. Matched tag counting & capability-first ranking counters (resume-verifiable, non-trait)
        is_counted_dim = dimension in _COUNTED_DIMENSIONS or (
            not is_hard and dimension in _NON_HARD_COUNTED_DIMENSIONS
        )
        if is_counted_dim and "resume" in methods:
            applicable_tag_count += 1
            if _is_confirmed_satisfied(row):
                tag_status = "matched"
                matched_tag_names.append(name)
                confirmed_resume_evidence_count += 1
                if level == "must" or is_hard:
                    confirmed_core_capability_count += 1
            elif _is_confirmed_contradiction(row):
                tag_status = "not_satisfied"
            elif _is_positive_partial(row):
                tag_status = "partial"
            else:
                tag_status = "unknown"
            tag_statuses.append({"name": name, "status": tag_status, "evidence": quote, "reason": reason})

        if dimension != "trait" and "resume" in methods:
            if not is_hard and level == "must" and _is_confirmed_contradiction(row):
                confirmed_must_mismatch_count += 1
            if (level == "must" or is_hard) and _is_positive_partial(row):
                positive_partial_must_count += 1

        # 4. Recommendation reasons (confirmed satisfied capability / experience / non-hard qualification/other, never trait)
        if is_counted_dim and _is_confirmed_satisfied(row):
            rendered = f"{name}：{quote}" if quote else name
            if rendered not in recommendation_reasons:
                recommendation_reasons.append(rendered)

        # 5. Preference signals (non-trait preferred criteria satisfied)
        if level == "preferred" and dimension != "trait" and _is_confirmed_satisfied(row):
            preference_signals.append({
                "item": name,
                "criterion_id": cid,
                "evidence": quote,
                "evidence_status": ev_status,
                "reason": reason,
            })

        # 6. Interview focus (interview pending or trait dimension)
        if channel_status.get("interview") == "pending" or (dimension == "trait" and not _is_confirmed_satisfied(row)):
            interview_focus.append({
                "item": name,
                "reason": reason or "该项需在面试中确认",
                "question_direction": str(cdef.get("definition") or "围绕实际经历提问"),
            })

        # 7. Non-hard-filter must items needing verification
        if not is_hard and level == "must" and dimension != "trait":
            if "resume" in methods and not _is_confirmed_satisfied(row):
                note = {"item": name, "reason": reason or f"{name}需人工/电话确认"}
                needs_verification.append(note)
                substantive_needs_verification.append(note)

    # 8. Hiring manager delta requirements (never mutate frozen Policy)
    fields = (request.get("request") or {}).get("fields") or {}
    for extra in _split_explicit_requirements(fields.get("extra_hard_requirements")):
        note = {"item": extra, "reason": "本次招聘补充要求，需在沟通或面试中确认"}
        needs_verification.append(note)
        routine_verification_notes.append(note)

    decision = "fail" if fail_reasons or veto_items else "pass"
    hard_summary = {
        "pass": decision == "pass",
        "mode": "policy_v2",
        "items": hard_items,
        "details": {},
    }
    return {
        "schema_version": "5.0",
        "ranking_schema": "policy_v2_cap_first",
        "decision_status": "DECISION_COMPLETE",
        "candidate_id": str(facts.get("candidate_id") or ""),
        "name": facts.get("name"),
        "policy_id": str(policy_snapshot.get("policy_id") or ""),
        "policy_version": policy_snapshot.get("version"),
        "request_id": str(request.get("request_id") or ""),
        "decision": decision,
        "hard_check_summary": hard_summary,
        "fail_reasons": fail_reasons,
        "veto_items": veto_items,
        "needs_verification": needs_verification,
        "substantive_needs_verification": substantive_needs_verification,
        "substantive_needs_verification_count": len(substantive_needs_verification),
        "routine_verification_notes": routine_verification_notes,
        "interview_focus": interview_focus,
        "preference_signals": preference_signals,
        "recommendation_reasons": recommendation_reasons[:4],
        "confirmed_resume_evidence_count": confirmed_resume_evidence_count,
        "confirmed_must_mismatch_count": confirmed_must_mismatch_count,
        "confirmed_core_capability_count": confirmed_core_capability_count,
        "unconfirmed_hard_filter_count": unconfirmed_hard_filter_count,
        "positive_partial_must_count": positive_partial_must_count,
        "matched_tag_count": len(matched_tag_names),
        "matched_tag_names": matched_tag_names,
        "tag_statuses": tag_statuses,
        "applicable_tag_count": applicable_tag_count,
        "tag_match_source": "policy_evidence",
    }
