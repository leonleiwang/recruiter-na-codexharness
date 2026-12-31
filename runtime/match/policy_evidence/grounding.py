"""B3 精简收敛架构的确定性原文定位、跨字段一致性校验与逐判据评估构建（§7.2 / §7.3 / §7.4）。

核心职责分工（输入端详细化、LLM 判断端精简化、程序端确定性化）：
1. LLM 输出 criterion_result、evidence_status、原文引文 {source_id, quote}及 reasoning_summary；
2. 程序端负责计算精确 Python Unicode [start, end) 坐标与 source_hash（绝不采信模型 offset）；
3. 程序端强制实施一致性护栏：
   - satisfied / not_satisfied 必须有至少 1 条已验证原文引文，单次模式要求 confirmed；
   - confirmed / partial 必须有至少 1 条已验证原文引文；
   - none 时不允许携带已验证支撑引文冲突；
   - 坏引文/歧义引文保留为 rejected/ambiguous 并触发复核，绝不静默删掉伪装成无证据 (none)；
4. level 与 decision_mode 严格从冻结 Policy 只读拷贝，模型不可覆盖。
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from match.resume.quote_location import QuoteMatchError, normalize_source_text
from match.resume.segments import resolve_segment_quote

from .contracts import generate_opaque_id
from .experience import cited_experience_months, minimum_experience_months

_MODEL_EVIDENCE_KEYS = frozenset({"source_id", "quote"})
_ALLOWED_RESULTS = ("satisfied", "not_satisfied", "unknown")
_PRACTICE_VERBS = r"(?:设计|开发|实现|负责|参与|从事|完成|取得|获得|使用|操作|主导|实施|部署|维护|做过)"
_NEGATED_PRACTICE = re.compile(
    rf"(?:从未|未曾|尚未|没有|并未)\s*(?:独立|亲自|实际|直接|负责过)?\s*{_PRACTICE_VERBS}"
)
_LEARNING_ONLY = re.compile(r"(?:仅仅?|只(?:是)?)\s*(?:学习|自学|参加培训|练习)")
_OTHER_SUBJECT = re.compile(
    rf"(?:^|[，,。；;：:\n])\s*(?:由\s*)?(?:(?:我的?|其他|另一位|项目|所在)?(?:同事|团队)|他人|别人)"
    rf"\s*(?:从未|未曾|尚未|没有|并未|曾|独立|实际)?\s*{_PRACTICE_VERBS}"
)
_SELF_CONTRADICTORY_SATISFIED_RE = re.compile(
    r"(?:应(?:该)?(?:判|归)?为|故判为?|判为|判定为|按|属于|属)\s*(?:部分支撑|部分匹配|部分满足|部分缺口|部分证据)"
    r"|(?<![不非未无])(?:不足|不到|不满|未满|未达到?|低于)\s*(?:\d+(?:\.\d+)?\s*(?:个月|年|篇|例|人)(?!上限)|千人(?:体量|规模|量级)?|门槛|最低(?:年限|要求))"
)
_CONCESSIVE_OR_NEGATED_RE = re.compile(r"虽|虽然|即使|哪怕|并非|不是|不仅|不只|不止|不按|不属|未因|不得|(?<![不非])不$")


def _has_self_contradictory_satisfied_reasoning(reasoning: str) -> bool:
    if not reasoning:
        return False
    for match in _SELF_CONTRADICTORY_SATISFIED_RE.finditer(reasoning):
        prefix = reasoning[max(0, match.start() - 10):match.start()]
        clause_prefix = re.split(r"[，,。；;\n]", prefix)[-1]
        if _CONCESSIVE_OR_NEGATED_RE.search(clause_prefix):
            continue
        return True
    return False


def validate_evidence_item(
    raw_item: Any,
    *,
    criterion: Mapping[str, Any],
    segmented_resume: Mapping[str, Any],
    item_index: int,
) -> tuple[dict[str, Any], list[str]]:
    """校验单条 B3 原文引文并通过 resolve_segment_quote 计算精确 Unicode 坐标。"""
    cid = criterion["criterion_id"]
    ev_id = generate_opaque_id("EV", [cid, item_index, str(raw_item)[:128]])
    validation_issues: list[str] = []
    error_codes: list[str] = []

    if not isinstance(raw_item, Mapping):
        return {
            "evidence_id": ev_id,
            "criterion_id": cid,
            "source_ref": None,
            "grounding_status": "rejected",
            "validation_issues": ["evidence_item_not_object"],
        }, ["MODEL_INVALID_OUTPUT"]

    actual_keys = set(raw_item.keys())
    if actual_keys != _MODEL_EVIDENCE_KEYS:
        missing_k = sorted(_MODEL_EVIDENCE_KEYS - actual_keys)
        extra_k = sorted(actual_keys - _MODEL_EVIDENCE_KEYS)
        if missing_k:
            validation_issues.append(f"missing_fields:{','.join(missing_k)}")
        if extra_k:
            validation_issues.append(f"extra_fields:{','.join(extra_k)}")
        error_codes.append("MODEL_INVALID_OUTPUT")

    source_id = raw_item.get("source_id")
    quote = raw_item.get("quote")
    grounding_status = "verified"
    source_ref: dict[str, Any] | None = None

    if not isinstance(source_id, str) or not source_id.strip() or not isinstance(quote, str) or not quote.strip():
        grounding_status = "rejected"
        validation_issues.append("invalid_source_or_quote")
        error_codes.append("QUOTE_INVALID")
    else:
        try:
            located = resolve_segment_quote(
                segmented_resume, source_id, quote, normalize=True, allow_cross_segment=True,
            )
            field_path = None
            if located.get("kind") == "structured_field" and isinstance(located.get("path"), list):
                field_path = ".".join(str(p) for p in located["path"])
            source_ref = {
                "segment_id": located["segment_id"],
                "source_kind": located["kind"],
                "source_hash": located["source_hash"],
                "field_path": field_path,
                "start": located["start"],
                "end": located["end"],
                "quote": located["quote"],
            }
            if "tier" in located:
                source_ref["tier"] = located["tier"]
        except QuoteMatchError as exc:
            if exc.reason == "source_quote_ambiguous":
                grounding_status = "ambiguous"
                validation_issues.append("quote_ambiguous_in_segment")
                error_codes.append("QUOTE_AMBIGUOUS")
            else:
                grounding_status = "rejected"
                validation_issues.append("quote_not_found_in_segment")
                error_codes.append("QUOTE_INVALID")
        except ValueError:
            grounding_status = "rejected"
            validation_issues.append("unknown_or_invalid_segment")
            error_codes.append("QUOTE_INVALID")

    if "MODEL_INVALID_OUTPUT" in error_codes:
        grounding_status = "rejected"

    return {
        "evidence_id": ev_id,
        "criterion_id": cid,
        "source_ref": source_ref,
        "grounding_status": grounding_status,
        "validation_issues": list(dict.fromkeys(validation_issues)),
    }, list(dict.fromkeys(error_codes))


def _deduplicate_verified_evidence(evidence_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """折叠同一来源内的重复或被包含冗余引文，保留非 verified 项以防隐藏坏引文。"""
    verified_spans: list[tuple[str, str, int, int]] = []
    for ev in evidence_items:
        if ev["grounding_status"] != "verified":
            continue
        ref = ev["source_ref"]
        verified_spans.append((ref["segment_id"], ref["source_hash"], ref["start"], ref["end"]))

    deduped: list[dict[str, Any]] = []
    seen_exact: set[tuple[str, str | None, int, int]] = set()
    for ev in evidence_items:
        if ev["grounding_status"] != "verified":
            deduped.append(ev)
            continue
        ref = ev["source_ref"]
        exact_key = (ref["source_hash"], ref.get("field_path"), ref["start"], ref["end"])
        if exact_key in seen_exact:
            continue
        seg_id, src_hash, start, end = ref["segment_id"], ref["source_hash"], ref["start"], ref["end"]
        strictly_contained = any(
            o_seg == seg_id and o_hash == src_hash and o_start <= start and end <= o_end and (o_start, o_end) != (start, end)
            for o_seg, o_hash, o_start, o_end in verified_spans
        )
        if strictly_contained:
            continue
        seen_exact.add(exact_key)
        deduped.append(ev)
    return deduped


def build_criterion_assessment(
    criterion: Mapping[str, Any],
    raw_assessment: Mapping[str, Any] | None,
    *,
    segmented_resume: Mapping[str, Any],
    mode: str = "ternary",
    consistency_result: bool = False,
    processing_override: str | None = None,
    override_error_code: str | None = None,
    override_reason: str | None = None,
    v2_rules: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建单条判据的确定性 B3 评估对象（CriterionAssessment），强制执行跨字段一致性护栏。"""
    cid = criterion["criterion_id"]
    level = criterion["level"]
    v2 = "verification_methods" in criterion
    decision_mode = None if v2 else criterion["decision_mode"]
    metadata = {"criterion_id": cid, "level": level}
    if not v2:
        metadata["decision_mode"] = decision_mode
    allowed_statuses = ("confirmed", "none") if mode == "binary" and not consistency_result else ("confirmed", "partial", "none")

    # 1. 技术失败 / 遗漏 / 重复等异常路径：绝不伪装为无证据 (none)
    if processing_override is not None:
        return {
            **metadata,
            "processing_status": processing_override,
            "criterion_result": "unknown",
            "evidence_status": None,
            "evidence": [],
            "reasoning_summary": "",
            "needs_review": True,
            "review_reasons": [override_reason] if override_reason else ["processing_incomplete"],
            "error_codes": [override_error_code] if override_error_code else [],
        }

    if raw_assessment is None or not isinstance(raw_assessment, Mapping):
        return {
            **metadata,
            "processing_status": "unprocessed",
            "criterion_result": "unknown",
            "evidence_status": None,
            "evidence": [],
            "reasoning_summary": "",
            "needs_review": True,
            "review_reasons": ["missing_from_model_output"],
            "error_codes": ["MISSING_CRITERION"],
        }

    raw_res = raw_assessment.get("criterion_result")
    raw_stat = raw_assessment.get("evidence_status")
    raw_ev_list = raw_assessment.get("evidence")
    reasoning_summary = raw_assessment.get("reasoning_summary")

    if (
        raw_res not in _ALLOWED_RESULTS
        or raw_stat not in allowed_statuses
        or not isinstance(raw_ev_list, list)
        or not isinstance(reasoning_summary, str)
    ):
        return {
            **metadata,
            "processing_status": "failed",
            "criterion_result": "unknown",
            "evidence_status": None,
            "evidence": [],
            "reasoning_summary": reasoning_summary if isinstance(reasoning_summary, str) else "",
            "needs_review": True,
            "review_reasons": ["invalid_assessment_fields"],
            "error_codes": ["MODEL_INVALID_OUTPUT"],
        }

    # 2. 原文定位校验
    evidence_items: list[dict[str, Any]] = []
    error_codes: list[str] = []
    review_reasons: list[str] = []

    for idx, raw_ev in enumerate(raw_ev_list):
        ev_item, ev_errs = validate_evidence_item(
            raw_ev,
            criterion=criterion,
            segmented_resume=segmented_resume,
            item_index=idx,
        )
        evidence_items.append(ev_item)
        error_codes.extend(ev_errs)

    evidence_items = _deduplicate_verified_evidence(evidence_items)
    verified = [ev for ev in evidence_items if ev["grounding_status"] == "verified"]
    has_bad_grounding = any(ev["grounding_status"] != "verified" for ev in evidence_items)
    segments = {seg["segment_id"]: seg for seg in segmented_resume["segments"]}

    # 3. 坏引文/歧义引文且无任何已验证引文 → 标 partial + evidence_status=None（绝不伪装成 none）
    if has_bad_grounding and not verified:
        review_reasons.append("invalid_or_ambiguous_quote")
        return {
            **metadata,
            "processing_status": "partial",
            "criterion_result": "unknown",
            "evidence_status": None,
            "evidence": evidence_items,
            "reasoning_summary": reasoning_summary,
            "needs_review": True,
            "review_reasons": list(dict.fromkeys(review_reasons)),
            "error_codes": list(dict.fromkeys(error_codes)),
        }

    # 4. B3 跨字段一致性护栏：
    # - satisfied / not_satisfied 需要至少一条已验证引文。双次核验允许保留结论和较弱的强度。
    # - confirmed / partial 必须有至少 1 条已验证引文
    # - none 不能声称 satisfied / not_satisfied，且在 ternary 下携带非空引文须标复核
    if "MODEL_INVALID_OUTPUT" in error_codes:
        review_reasons.append("invalid_evidence_fields")
    if raw_res in ("satisfied", "not_satisfied"):
        practice_only = (v2_rules["practice_required"] if v2_rules is not None else
                         set(criterion["evidence_standard"]["allowed_evidence_kinds"]) <= {"work_claim", "project_claim"})
        prohibited = v2_rules is not None and v2_rules["prohibited_fact"]
        decisive_quotes = [
            normalize_source_text(ev["source_ref"]["quote"])
            for ev in verified
            if segments[ev["source_ref"]["segment_id"]].get("segment_kind") != "experience_date"
        ]
        accepted_strength = raw_stat == "confirmed" or (consistency_result and raw_stat == "partial")
        if not accepted_strength or not decisive_quotes:
            review_reasons.append("decisive_result_without_confirmed_quote")
        for quote in decisive_quotes:
            if _OTHER_SUBJECT.search(quote):
                review_reasons.append("evidence_explicitly_attributed_to_others")
            if raw_res == "satisfied" and not prohibited and _NEGATED_PRACTICE.search(quote):
                review_reasons.append("negated_practice_cannot_support")
            if raw_res == "satisfied" and practice_only and _LEARNING_ONLY.search(quote):
                review_reasons.append("learning_only_is_not_practice")
    elif raw_stat in ("confirmed", "partial") and not verified:
        review_reasons.append("evidence_status_without_verified_quote")
    elif v2 and raw_stat == "confirmed":
        review_reasons.append("uncertain_result_with_confirmed_evidence")
    if raw_stat == "none" and raw_ev_list and mode == "ternary":
        review_reasons.append("none_with_incompatible_evidence")

    if review_reasons:
        error_codes.append("MODEL_INVALID_OUTPUT")
        return {
            **metadata,
            "processing_status": "partial",
            "criterion_result": "unknown",
            "evidence_status": None,
            "evidence": evidence_items,
            "reasoning_summary": reasoning_summary,
            "needs_review": True,
            "review_reasons": list(dict.fromkeys(review_reasons)),
            "error_codes": list(dict.fromkeys(error_codes)),
        }

    processing_status = "partial" if has_bad_grounding else "processed"
    if has_bad_grounding:
        review_reasons.append("partial_quote_validation_failure")

    criterion_result: str = raw_res
    evidence_status: str | None = raw_stat
    threshold = (v2_rules["experience_threshold"] if v2_rules is not None else minimum_experience_months(criterion)) \
        if raw_res == "satisfied" else None
    if threshold is not None and cited_experience_months(verified, segments) < threshold:
        criterion_result = "unknown"
        evidence_status = "partial" if mode == "ternary" else None
        if mode == "binary":
            processing_status = "partial"
        review_reasons.append("relevant_experience_duration_unverified")

    if criterion_result == "satisfied" and _has_self_contradictory_satisfied_reasoning(reasoning_summary):
        criterion_result = "unknown"
        evidence_status = "partial" if mode == "ternary" else None
        if mode == "binary":
            processing_status = "partial"
        review_reasons.append("reasoning_label_conflict")

    # 5. 确定 needs_review 与 review_reasons
    if criterion_result == "not_satisfied":
        needs_review = True
        review_reasons.append("explicit_contradiction")
    elif criterion_result == "satisfied":
        needs_review = has_bad_grounding or evidence_status == "partial" or decision_mode == "interview_verify"
        if evidence_status == "partial":
            review_reasons.append("partial_support")
        if decision_mode == "interview_verify":
            review_reasons.append("interview_verification_required")
    elif evidence_status == "partial":
        needs_review = True
        review_reasons.append("partial_support")
    elif evidence_status == "confirmed":
        # unknown + confirmed（例如正反冲突或需业务裁定）
        needs_review = True
        review_reasons.append("confirmed_evidence_needs_review")
    else:
        # unknown + none（未提及 ≠ 反证）
        needs_review = bool(review_reasons) or level == "must" or decision_mode in ("hard_gate", "interview_verify")
        if decision_mode == "interview_verify":
            review_reasons.append("interview_verification_required")
        elif needs_review and not review_reasons:
            review_reasons.append("no_resume_evidence")

    return {
        **metadata,
        "processing_status": processing_status,
        "criterion_result": criterion_result,
        "evidence_status": evidence_status,
        "evidence": evidence_items,
        "reasoning_summary": reasoning_summary,
        "needs_review": needs_review,
        "review_reasons": list(dict.fromkeys(review_reasons)),
        "error_codes": list(dict.fromkeys(error_codes)),
    }
