"""Controlled 3-tier candidate bucketing on top of recommendation_order_key.

Supports:
- `deterministic_v1` (default when `RECRUITER_TIER_LLM_REFINE` != "1"): pure Python
  deterministic bucketing with zero extra LLM latency/cost.
- `hybrid_v1` (when `RECRUITER_TIER_LLM_REFINE=1` and a structured model is supplied):
  Python deterministic base tiers + anonymized, strictly bounded LLM ±1 refinement
  between T1 and T2 (never touching T3 or REJECTED, <=40% cap, sensitive-word guard).
"""

from __future__ import annotations

import math
import os
import re
from typing import Any

TIER_MODE = "deterministic_v1"
HYBRID_TIER_MODE = "hybrid_v1"
TIER_ORDER = ("T1", "T2", "T3")
TIER_LABELS: dict[str, str] = {
    "T1": "第一梯队（优先推荐）",
    "T2": "第二梯队（达标备选）",
    "T3": "特例潜力",
    "LOW": "低匹配备选",
    "REJECTED": "硬门槛未通过",
}
TIER_BADGES: dict[str, str] = {
    "T1": "🏆 第一梯队·优先推荐",
    "T2": "👍 第二梯队·达标备选",
    "T3": "💡 特例潜力",
    "LOW": "📎 低匹配",
    "REJECTED": "❌ 硬门槛未通过",
}
_COUNTED_DIMENSIONS = {"capability", "experience"}

_LLM_REFINE_TASK = (
    "你是招聘横向分档复核助手。下面是同一岗位的匿名候选人（C01/C02…），已按硬性/必选判据完成了基础分档（T1/T2）。\n"
    "请你仅依据岗位核心职责和候选人已核验的工作亮点/优先条件/缺口，做克制的横向角色契合度复核：\n"
    "1. 为每位候选人生成一个 4～8 个中文字的客观业务侧重标签 `role_tag`（如「临床遗传解读」「肿瘤生信分析」「多省社保实操」），"
    "严格从 `highlights`、`matched_tags`、`preferred_matches` 提炼正面业务方向，严禁根据 `gaps` 打负面标签（如「学习期」「经验不足」）。\n"
    "2. 仅允许以下两种 ±1 档微调（其余一律填 keep）：\n"
    "   - `demote_to_t2`：仅限 base_tier=T1 的候选人，当其角色明显偏离岗位核心（例如纯后台/纯实验/非对口业务，缺少核心交付证据）时下调；\n"
    "   - `promote_to_t1`：仅限 base_tier=T2 的候选人，当其核心业务高度对口/有突出可验证成果亮点，或命中了高含金量的核心领域优先条件"
    "（见 `preferred_matches`，如多年对口细分实操、稀缺技术平台、临床报告解读等核心经验）且无实锤反证时上调，并在 `reason` 中明确说明命中的优先项；"
    "若仅命中普通弱优先（如通用工具 Git、英语六级等锦上添花项），不要随意提档。\n"
    "3. 保持克制：调档人数不得超过本批候选人总数的 40%；不要仅因年限或学校强行调档。\n"
    "4. 严禁依据或提及性别、年龄、婚育、民族、宗教、户籍、健康、毕业院校等个人敏感属性。\n"
    "5. 每条必须输出简短客观的 `reason`（调档时写清具体岗位契合、优先项含金量或偏离依据）。\n"
    "严格按 JSON Schema 返回。"
)

_LLM_REFINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "action", "role_tag", "reason"],
                "properties": {
                    "code": {"type": "string"},
                    "action": {"type": "string", "enum": ["keep", "promote_to_t1", "demote_to_t2"]},
                    "role_tag": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        }
    },
}


def _has_sensitive_text(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", str(text or ""))
    if not cleaned:
        return False
    from rn.agent.temp_policy import _SENSITIVE_CRITERION_RE
    return bool(_SENSITIVE_CRITERION_RE.search(cleaned))


def _core_score(item: dict[str, Any]) -> int:
    if "confirmed_core_capability_count" in item:
        return int(item.get("confirmed_core_capability_count") or 0)
    return int(item.get("matched_tag_count") or 0)


def _tag_score(item: dict[str, Any]) -> int:
    return int(item.get("matched_tag_count") or 0)


def _estimate_total_must(
    recommendations: list[dict[str, Any]],
    policy_snapshot: dict[str, Any] | None,
) -> int:
    if isinstance(policy_snapshot, dict) and isinstance(policy_snapshot.get("criteria"), list):
        hard_ids = set(policy_snapshot.get("hard_filter_ids") or [])
        red_ids = set(policy_snapshot.get("red_line_ids") or [])
        count = 0
        for crit in policy_snapshot["criteria"]:
            if not isinstance(crit, dict):
                continue
            cid = str(crit.get("criterion_id") or "")
            if cid in red_ids:
                continue
            dim = str(crit.get("dimension") or "").strip().lower()
            is_counted = dim in _COUNTED_DIMENSIONS or (
                cid not in hard_ids and dim in {"qualification", "other"}
            )
            if not is_counted:
                continue
            methods = crit.get("verification_methods")
            if methods is not None and "resume" not in methods:
                continue
            level = str(crit.get("level") or "").strip().lower()
            if level == "must" or cid in hard_ids:
                count += 1
        if count > 0:
            return count

    max_core = max((_core_score(c) for c in recommendations), default=0)
    max_applicable = max((int(c.get("applicable_tag_count") or 0) for c in recommendations), default=0)
    return max(max_core, max_applicable)


def _clip(text: str, limit: int = 18) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _t3_highlight(item: dict[str, Any]) -> str:
    matched = int(item.get("matched_tag_count") or 0)
    total = int(item.get("applicable_tag_count") or 0)
    ratio = f"（匹配 {matched}/{total}）" if total > 0 else ""

    if int(item.get("confirmed_must_mismatch_count") or 0) == 1:
        for entry in (item.get("tag_statuses") or []):
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status") or "").strip().lower()
            if status in {"not_satisfied", "not_matched", "mismatch"}:
                name = _clip(entry.get("name") or "1项要求", 14)
                return f"{name}有差距，核心能力匹配{ratio}"
        return f"1项要求有差距，核心能力匹配{ratio}"

    if int(item.get("unconfirmed_hard_filter_count") or 0) >= 1:
        hard_items = ((item.get("hard_check_summary") or {}).get("items")) or []
        for h in hard_items:
            if isinstance(h, dict) and str(h.get("status") or "").strip().lower() in {"unknown", "pending", "unconfirmed"}:
                name = _clip(h.get("name") or "硬条件", 12)
                return f"{name}待核实，核心能力匹配{ratio}"
        return f"关键条件待核实，核心能力匹配{ratio}"

    return f"单项待确认，核心能力匹配{ratio}"


def _annotate(item: dict[str, Any], tier: str, *, highlight: str = "") -> None:
    item["base_tier"] = tier
    item["final_tier"] = tier
    item["tier_adjusted"] = False
    item["tier_adjustment_reason"] = ""
    item["tier_role_tag"] = ""
    item["tier_highlight"] = highlight


def _should_run_llm_refine(
    t1_items: list[dict[str, Any]],
    t2_items: list[dict[str, Any]],
    *,
    t1_threshold: int = 1,
    use_all_tags: bool = False,
) -> bool:
    if not (t1_items or t2_items):
        return False
    score_of = _tag_score if use_all_tags else _core_score
    min_for_pref_promote = max(1, t1_threshold - 2)
    has_t2_pref_candidate = any(
        len(x.get("preference_signals") or []) >= 1
        and int(x.get("confirmed_must_mismatch_count") or 0) == 0
        and int(x.get("unconfirmed_hard_filter_count") or 0) == 0
        and score_of(x) >= min_for_pref_promote
        for x in t2_items
    )
    if has_t2_pref_candidate:
        return True
    if len(t1_items) + len(t2_items) <= 3:
        return False
    if len(t1_items) > 4:
        return True
    if t1_items and t2_items:
        t1_min = min(score_of(x) for x in t1_items)
        t2_max = max(score_of(x) for x in t2_items)
        tie_count = sum(1 for x in (*t1_items, *t2_items) if score_of(x) in {t1_min, t2_max})
        if tie_count >= 3:
            return True
    return False


def _build_anonymous_payload(
    sent: list[dict[str, Any]],
    *,
    position_title: str,
    policy_snapshot: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    code_map: dict[str, dict[str, Any]] = {}
    candidates_payload: list[dict[str, Any]] = []
    for idx, item in enumerate(sent, 1):
        code = f"C{idx:02d}"
        code_map[code] = item
        matched_tags = [
            _clip(n, 20)
            for n in (item.get("matched_tag_names") or [])[:6]
            if str(n or "").strip()
        ]
        highlights = [
            _clip(r, 80)
            for r in (item.get("recommendation_reasons") or [])[:3]
            if str(r or "").strip()
        ]
        gaps: list[str] = []
        for entry in (item.get("tag_statuses") or []):
            if not isinstance(entry, dict):
                continue
            st = str(entry.get("status") or "").strip().lower()
            if st in {"partial", "unknown", "not_satisfied", "not_matched", "mismatch"}:
                nm = _clip(entry.get("name") or "", 20)
                rs = _clip(entry.get("reason") or "", 40)
                if nm:
                    gaps.append(f"{nm}（{rs}）" if rs else nm)
            if len(gaps) >= 3:
                break
        if not gaps:
            for nv in (item.get("needs_verification") or [])[:3]:
                if isinstance(nv, dict) and str(nv.get("item") or "").strip():
                    gaps.append(_clip(nv["item"], 24))
        preferred_matches = [
            {
                "item": _clip(p.get("item") or "", 32),
                "evidence": _clip(p.get("evidence") or p.get("reason") or "", 70),
            }
            for p in (item.get("preference_signals") or [])
            if isinstance(p, dict) and str(p.get("item") or "").strip()
        ]
        total = int(item.get("applicable_tag_count") or 0)
        matched = int(item.get("matched_tag_count") or 0)
        candidates_payload.append({
            "code": code,
            "base_tier": item["base_tier"],
            "matched_ratio": f"{matched}/{total}" if total > 0 else "",
            "matched_tags": matched_tags,
            "preferred_matches": preferred_matches,
            "highlights": highlights,
            "gaps": gaps,
        })

    core_criteria: list[str] = []
    if isinstance(policy_snapshot, dict):
        for crit in (policy_snapshot.get("criteria") or [])[:10]:
            if isinstance(crit, dict) and str(crit.get("name") or "").strip():
                core_criteria.append(_clip(crit["name"], 32))

    payload = {
        "position_title": str(position_title or "目标岗位"),
        "core_criteria": core_criteria,
        "candidates": candidates_payload,
    }
    return payload, code_map


def _run_llm_refine(
    t1_items: list[dict[str, Any]],
    t2_items: list[dict[str, Any]],
    *,
    model: Any,
    position_title: str,
    policy_snapshot: dict[str, Any] | None,
    t1_threshold: int = 1,
    use_all_tags: bool = False,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    score_of = _tag_score if use_all_tags else _core_score
    sent = [*t1_items, *t2_items][:15]
    max_changes = max(1, math.floor(len(sent) * 0.4))
    min_promote_core = max(1, t1_threshold - 2)
    payload, code_map = _build_anonymous_payload(
        sent, position_title=position_title, policy_snapshot=policy_snapshot,
    )
    try:
        raw = model.generate(_LLM_REFINE_TASK, payload, _LLM_REFINE_SCHEMA, timeout_seconds=timeout_seconds)
    except Exception as exc:
        return {"status": f"fallback:{type(exc).__name__}", "sent": len(sent), "applied": 0, "max_changes": max_changes}

    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return {"status": "fallback:invalid_schema", "sent": len(sent), "applied": 0, "max_changes": max_changes}

    applied = 0
    rejected_guardrail = 0
    seen_codes: set[str] = set()
    for row in raw["items"]:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        if not code or code not in code_map or code in seen_codes:
            continue
        seen_codes.add(code)
        item = code_map[code]

        role_tag = " ".join(str(row.get("role_tag") or "").split())[:10]
        if role_tag and not _has_sensitive_text(role_tag):
            item["tier_role_tag"] = role_tag

        action = str(row.get("action") or "keep").strip()
        reason = _clip(str(row.get("reason") or ""), 80)
        if action == "keep":
            continue

        if applied >= max_changes:
            rejected_guardrail += 1
            continue
        if not reason or _has_sensitive_text(reason):
            rejected_guardrail += 1
            continue
        if action == "demote_to_t2" and item["base_tier"] == "T1":
            item["final_tier"] = "T2"
            item["tier_adjusted"] = True
            item["tier_adjustment_reason"] = reason
            applied += 1
        elif action == "promote_to_t1" and item["base_tier"] == "T2":
            if (
                int(item.get("confirmed_must_mismatch_count") or 0) == 0
                and int(item.get("unconfirmed_hard_filter_count") or 0) == 0
                and score_of(item) >= min_promote_core
            ):
                item["final_tier"] = "T1"
                item["tier_adjusted"] = True
                item["tier_adjustment_reason"] = reason
                applied += 1
            else:
                rejected_guardrail += 1
        else:
            rejected_guardrail += 1

    return {
        "status": "applied",
        "sent": len(sent),
        "applied": applied,
        "rejected_guardrail": rejected_guardrail,
        "max_changes": max_changes,
    }


def assign_candidate_tiers(
    recommendations: list[dict[str, Any]],
    rejected_candidates: list[dict[str, Any]],
    *,
    policy_snapshot: dict[str, Any] | None = None,
    model: Any | None = None,
    position_title: str = "",
    llm_refine: bool | None = None,
) -> dict[str, Any]:
    """Assign T1/T2/T3/LOW/REJECTED tiers with optional bounded LLM ±1 refinement."""
    pure_must_total = _estimate_total_must(recommendations, policy_snapshot)
    max_applicable = max((int(c.get("applicable_tag_count") or 0) for c in recommendations), default=0)
    use_all_tags = pure_must_total <= 2 and max_applicable >= 4
    score_of = _tag_score if use_all_tags else _core_score
    effective_total = max_applicable if use_all_tags else pure_must_total
    min_abs = max(1, math.ceil(effective_total * 0.5)) if effective_total > 0 else 1
    t3_min_core = max(1, min_abs - 1)

    t3_candidates: list[dict[str, Any]] = []
    clean_candidates: list[dict[str, Any]] = []
    low_candidates: list[dict[str, Any]] = []
    for item in recommendations:
        score = score_of(item)
        mismatch = int(item.get("confirmed_must_mismatch_count") or 0)
        unconf_hard = int(item.get("unconfirmed_hard_filter_count") or 0)
        if score >= t3_min_core and mismatch <= 1 and (mismatch == 1 or unconf_hard >= 1):
            _annotate(item, "T3", highlight=_t3_highlight(item))
            t3_candidates.append(item)
        elif mismatch == 0 and unconf_hard == 0 and (score >= 1 or effective_total == 0):
            clean_candidates.append(item)
        else:
            _annotate(item, "LOW")
            low_candidates.append(item)

    scores = sorted((score_of(c) for c in clean_candidates), reverse=True)
    if len(scores) >= 2 and (scores[0] - scores[1]) >= 2:
        anchor = scores[1]
    else:
        anchor = scores[0] if scores else 0
    t1_threshold = max(min_abs, anchor - 1) if anchor > 0 else min_abs

    t1_items: list[dict[str, Any]] = []
    t2_items: list[dict[str, Any]] = []
    for item in clean_candidates:
        score = score_of(item)
        pref_count = len(item.get("preference_signals") or [])
        if use_all_tags:
            qualifies_t1 = score >= t1_threshold and score >= 1
        else:
            qualifies_t1 = (score >= t1_threshold and score >= 1) or (
                score >= max(1, t1_threshold - 1) and pref_count >= 2
            )
        if qualifies_t1:
            _annotate(item, "T1")
            t1_items.append(item)
        else:
            _annotate(item, "T2")
            t2_items.append(item)

    for item in rejected_candidates:
        _annotate(item, "REJECTED")

    use_llm = (os.environ.get("RECRUITER_TIER_LLM_REFINE", "1").strip() != "0") if llm_refine is None else bool(llm_refine)
    tier_mode = TIER_MODE
    llm_refine_meta: dict[str, Any] = {"status": "disabled", "sent": 0, "applied": 0}
    if use_llm and model is not None:
        if _should_run_llm_refine(t1_items, t2_items, t1_threshold=t1_threshold, use_all_tags=use_all_tags):
            llm_refine_meta = _run_llm_refine(
                t1_items,
                t2_items,
                model=model,
                position_title=position_title,
                policy_snapshot=policy_snapshot,
                t1_threshold=t1_threshold,
                use_all_tags=use_all_tags,
            )
            if llm_refine_meta.get("status") == "applied":
                tier_mode = HYBRID_TIER_MODE
        else:
            llm_refine_meta = {"status": "skipped_trigger", "sent": 0, "applied": 0}

    t1_ids = [str(item.get("candidate_id") or "") for item in recommendations if item.get("final_tier") == "T1"]
    t2_ids = [str(item.get("candidate_id") or "") for item in recommendations if item.get("final_tier") == "T2"]
    t3_ids = [str(item.get("candidate_id") or "") for item in recommendations if item.get("final_tier") == "T3"]
    low_ids = [str(item.get("candidate_id") or "") for item in recommendations if item.get("final_tier") == "LOW"]
    rejected_ids = [str(item.get("candidate_id") or "") for item in rejected_candidates]

    t3_highlights = [
        {
            "candidate_id": str(item.get("candidate_id") or ""),
            "name": str(item.get("name") or item.get("candidate_id") or "候选人"),
            "highlight": str(item.get("tier_highlight") or ""),
        }
        for item in t3_candidates
    ]

    return {
        "tier_mode": tier_mode,
        "tiers": {
            "T1": t1_ids,
            "T2": t2_ids,
            "T3": t3_ids,
            "LOW": low_ids,
            "REJECTED": rejected_ids,
        },
        "tier_counts": {
            "T1": len(t1_ids),
            "T2": len(t2_ids),
            "T3": len(t3_ids),
            "LOW": len(low_ids),
            "REJECTED": len(rejected_ids),
        },
        "t3_highlights": t3_highlights,
        "tier_meta": {
            "anchor": anchor,
            "min_abs": min_abs,
            "t1_threshold": t1_threshold,
            "t3_min_core": t3_min_core,
            "total_must": effective_total,
            "pure_must_total": pure_must_total,
            "score_basis": "all_tags" if use_all_tags else "core_must",
            "llm_refine_enabled": use_llm,
            "llm_refine": llm_refine_meta,
        },
    }
