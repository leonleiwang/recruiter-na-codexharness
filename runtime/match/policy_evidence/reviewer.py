"""对已冻结 Policy 执行全文证据核验（单份与批量，§7 / §8 / §10）。

核心纪律：
1. 只读已冻结 Policy（强制重验 state=='frozen' 与 snapshot_sha256），不写 Policy、不访问旧全局字典。
2. 默认两次独立的完整原文核验，关闭内部段落检索；超预算显式返回 failed/INPUT_BUDGET_EXCEEDED，绝不静默截断。
3. 严禁未授权联网或将未脱敏个人联系信息送入联网模型。
4. 批量处理顺序稳定、单份失败隔离、Policy 无效则整批拒绝、支持双层预算控制。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import Any

from match.ingest.document import DocumentText, load_document
from match.llm.providers import StructuredModel, provider_calls
from match.resume.quote_location import QuoteMatchError, locate_quote, normalize_source_text
from match.resume.segments import build_resume_segments, resolve_segment_quote

from .config import RunConfig, invoke_structured_model
from .contracts import (
    POLICY_V2_SCHEMA_VERSION,
    REVIEW_MODES,
    REVIEW_REPORT_SCHEMA_VERSION,
    PolicyEvidenceError,
    canonical_json,
    generate_opaque_id,
    validate_opaque_id,
    validate_policy_snapshot,
)
from .experience import minimum_experience_months
from .grounding import build_criterion_assessment, validate_evidence_item
from .redactor import private_resume_line_numbers
from .prompts import review_prompt_for_mode, review_schema_for_mode
from .policy_v2_runtime import (
    V2_REVIEW_PROMPT_VERSION, project_v2_criterion, require_v2_review_kind, v2_grounding_rules, v2_review_config,
    v2_review_task,
)
from .report import build_batch_report, build_review_report
from .source import contains_sensitive_text

_DOC_KINDS = ("file", "text", "structured")
_MODEL_ASSESSMENT_KEYS = frozenset({
    "criterion_id",
    "criterion_result",
    "evidence_status",
    "evidence",
    "reasoning_summary",
})


def make_document_input(
    source: str | Path | Mapping[str, Any] | DocumentText,
    *,
    kind: str = "text",
    document_id: str | None = None,
    redacted: bool = False,
    authorized_for_analysis: bool = False,
    authorized_for_network: bool = False,
    content_sha256: str | None = None,
) -> dict[str, Any]:
    """构造显式授权的 DocumentInput 对象（§7.1）。"""
    if kind not in _DOC_KINDS:
        raise PolicyEvidenceError("SOURCE_INVALID", f"不支持的文档类型 kind: {kind!r}")
    for name, value in (
        ("redacted", redacted),
        ("authorized_for_analysis", authorized_for_analysis),
        ("authorized_for_network", authorized_for_network),
    ):
        if type(value) is not bool:
            raise PolicyEvidenceError("SOURCE_INVALID", f"document.{name} 必须是布尔值")
    did = validate_opaque_id(document_id, "document_id") if document_id else generate_opaque_id("DOC")
    return {
        "document_id": did,
        "kind": kind,
        "source": source,
        "content_sha256": content_sha256,
        "redacted": redacted,
        "authorized_for_analysis": authorized_for_analysis,
        "authorized_for_network": authorized_for_network,
    }


def _prepare_document(document: Mapping[str, Any], *, track_incomplete: bool = False) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """校验 DocumentInput 授权并复用 build_resume_segments 解析自然段。"""
    if not isinstance(document, Mapping):
        raise PolicyEvidenceError("SOURCE_INVALID", "document 必须是 DocumentInput 对象")

    did = validate_opaque_id(document.get("document_id"), "document_id", code="SOURCE_INVALID")
    kind = document.get("kind")
    if kind not in _DOC_KINDS:
        raise PolicyEvidenceError("SOURCE_INVALID", f"document.kind 非法: {kind!r}")
    if document.get("authorized_for_analysis") is not True:
        raise PolicyEvidenceError("AUTH_REQUIRED", f"文档 {did} 未获得分析授权 (authorized_for_analysis!=True)")

    redacted_text = document.get("redacted") is True
    raw_source = document.get("source")
    warnings: list[str] = []

    if kind == "file":
        if isinstance(raw_source, DocumentText):
            loaded: Any = raw_source
        elif isinstance(raw_source, (str, Path)):
            try:
                loaded = load_document(raw_source)
            except (OSError, RuntimeError, ValueError) as exc:
                raise PolicyEvidenceError("SOURCE_INVALID", f"无法读取或解析简历文件: {exc}") from None
        else:
            raise PolicyEvidenceError("SOURCE_INVALID", "kind='file' 时 source 必须是文件路径或 DocumentText")
    elif kind == "text":
        if not isinstance(raw_source, str):
            raise PolicyEvidenceError("SOURCE_INVALID", "kind='text' 时 source 必须是字符串")
        loaded = raw_source
    else:
        if not isinstance(raw_source, Mapping):
            raise PolicyEvidenceError("SOURCE_INVALID", "kind='structured' 时 source 必须是字段映射")
        loaded = raw_source
        raw_text = raw_source.get("raw_text")
        if raw_text is None or (isinstance(raw_text, str) and not raw_text.strip()):
            warnings.append("structured_source_only_no_fulltext")
            redacted_text = False

    try:
        original = loaded.text if isinstance(loaded, DocumentText) else (
            loaded.get("raw_text") if isinstance(loaded, Mapping) else loaded
        )
        segmented = build_resume_segments(
            loaded, redacted=redacted_text, experience_evidence=True,
            excluded_line_numbers=private_resume_line_numbers(original) if isinstance(original, str) else None,
        )
    except ValueError as exc:
        raise PolicyEvidenceError("DOCUMENT_EMPTY", str(exc)) from None

    warnings.extend(segmented.get("warnings", []))
    if track_incomplete and isinstance(loaded, DocumentText) and loaded.meta.get("incomplete") is True:
        warnings.append("document_source_incomplete")
    source_sha256 = segmented["source_fingerprint"]
    expected_hash = document.get("content_sha256")
    if expected_hash is not None and expected_hash != source_sha256:
        raise PolicyEvidenceError("SOURCE_INVALID", f"文档 {did} 的 content_sha256 与解析内容不一致")

    if not segmented["segments"]:
        raise PolicyEvidenceError("DOCUMENT_EMPTY", f"文档 {did} 解析后无可用自然段")

    first_kind = segmented["segments"][0]["source_ref"]["kind"]
    doc_ref = {
        "document_id": did,
        "source_sha256": source_sha256,
        "source_kind": first_kind,
    }
    return segmented, doc_ref, list(dict.fromkeys(warnings))


def _extract_delta_usage(model: object, prev_call_count: int) -> tuple[int | None, int | None, int]:
    """仅统计本次调用新增的真实模型用量，避免批量调用串扰；缺失时返回 None。"""
    calls = provider_calls(model)[prev_call_count:]
    if not calls:
        return None, None, 0
    in_vals = [(c.get("usage") or {}).get("prompt_tokens") for c in calls]
    out_vals = [(c.get("usage") or {}).get("completion_tokens") for c in calls]
    input_tokens = sum(in_vals) if all(type(v) is int for v in in_vals) else None
    output_tokens = sum(out_vals) if all(type(v) is int for v in out_vals) else None
    return input_tokens, output_tokens, len(calls)


def _interview_assessment(criterion: Mapping[str, Any]) -> dict[str, Any]:
    return build_criterion_assessment(
        criterion, None, segmented_resume={}, processing_override="not_applicable",
        override_reason=("resume_verification_not_applicable" if "verification_methods" in criterion
                         else "interview_verification_required"),
    )


def _uses_resume(criterion: Mapping[str, Any]) -> bool:
    if "verification_methods" in criterion:
        return "resume" in criterion["verification_methods"]
    return criterion["dimension"] != "trait"


def _unprocessed_assessments(
    criteria: Sequence[Mapping[str, Any]],
    *,
    error_code: str,
    reason: str,
    segmented_resume: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    empty_seg = segmented_resume or {"segments": [], "raw_text": ""}
    return [
        _interview_assessment(crit) if not _uses_resume(crit) else build_criterion_assessment(
            crit,
            None,
            segmented_resume=empty_seg,
            processing_override="unprocessed",
            override_error_code=error_code,
            override_reason=reason,
        )
        for crit in criteria
    ]


def _index_model_rows(
    parsed: dict[str, Any], allowed_cids: set[str], errors: list[dict[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, str]]:
    by_cid: dict[str, Mapping[str, Any]] = {}
    duplicate_cids: set[str] = set()
    invalid_cids: set[str] = set()
    seen: set[str] = set()

    for idx, row in enumerate(parsed["assessments"]):
        if not isinstance(row, Mapping):
            errors.append({"code": "MODEL_INVALID_OUTPUT", "message": f"assessments[{idx}] 不是对象"})
            continue
        cid = row.get("criterion_id")
        if not isinstance(cid, str) or cid not in allowed_cids:
            errors.append({"code": "UNKNOWN_CRITERION", "message": f"模型返回未知或非法 criterion_id: {cid!r}"})
            continue
        if cid in duplicate_cids:
            continue
        if cid in seen:
            duplicate_cids.add(cid)
            by_cid.pop(cid, None)
            errors.append({"code": "DUPLICATE_CRITERION", "message": f"模型返回重复 criterion_id: {cid}"})
            continue
        seen.add(cid)
        if set(row.keys()) != _MODEL_ASSESSMENT_KEYS:
            invalid_cids.add(cid)
            errors.append({"code": "MODEL_INVALID_OUTPUT", "message": f"判据 {cid} 评估字段不匹配"})
            continue
        by_cid[cid] = deepcopy(row)

    issues = {cid: "MODEL_INVALID_OUTPUT" for cid in invalid_cids}
    issues.update({cid: "DUPLICATE_CRITERION" for cid in duplicate_cids})
    return by_cid, issues


def _unique_context_quotes(segment: Mapping[str, Any], quote: str, segmented: Mapping[str, Any]) -> list[str]:
    candidates: list[str] = []
    for field in ("text", "context_label"):
        text = segment.get(field)
        if not text:
            continue
        try:
            locate_quote(text, quote, normalize=True)
        except QuoteMatchError as exc:
            if exc.reason != "source_quote_ambiguous":
                continue
            matches = exc.matches
        else:
            continue
        for start, end in matches:
            excerpt = text[max(0, start - 24):end + 24].strip()
            try:
                resolve_segment_quote(segmented, segment["source_id"], excerpt, normalize=True)
            except ValueError:
                continue
            if excerpt not in candidates:
                candidates.append(excerpt)
    return candidates


def _recheck_invalid_quotes(
    rows: dict[str, Mapping[str, Any]], *, criteria, rules, segmented, mode,
    model, task, payload, schema, config,
) -> int:
    def assess(cid, row):
        return build_criterion_assessment(
            criteria[cid], row, segmented_resume=segmented, mode=mode, v2_rules=rules[cid],
            consistency_result=config.verification_passes == 2,
        )

    quote_errors = {"QUOTE_INVALID", "QUOTE_AMBIGUOUS"}
    segments_by_id = {segment["source_id"]: segment for segment in payload["segments"]}
    issues: dict[str, list[dict[str, Any]]] = {}
    for cid, row in rows.items():
        evidence = row.get("evidence")
        if not isinstance(evidence, list):
            continue
        for index, raw in enumerate(evidence):
            _, errors = validate_evidence_item(
                raw, criterion=criteria[cid], segmented_resume=segmented, item_index=index,
            )
            codes = sorted(quote_errors.intersection(errors))
            if not codes:
                continue
            source_id = raw.get("source_id")
            segment = segments_by_id.get(source_id) if isinstance(source_id, str) else None
            issue: dict[str, Any] = {"error_codes": codes}
            if segment is not None:
                issue["source_id"] = source_id
                if "QUOTE_AMBIGUOUS" in codes:
                    excerpts = _unique_context_quotes(segment, raw["quote"], segmented)
                    if excerpts:
                        issue["unique_excerpts"] = excerpts
            issues.setdefault(cid, []).append(issue)
    if not issues:
        return 0

    affected = set(issues)
    query = {
        **payload,
        "criteria": [criterion for criterion in payload["criteria"] if criterion["criterion_id"] in affected],
        "groups": [group for group in payload["groups"] if affected.intersection(group["criterion_ids"])],
        "quote_recheck": [{"criterion_id": cid, "issues": details} for cid, details in issues.items()],
    }
    try:
        parsed, metadata = invoke_structured_model(
            model, task + "\n重新独立核验所列判据。QUOTE_AMBIGUOUS 表示引文重复，换用同一字段内含区分性上下文的原文。"
            "unique_excerpts 如有提供，是同一 source_id 下能够唯一定位的候选原文；仅选实际支持判据的候选，或另选能唯一定位的原文。"
            "QUOTE_INVALID 时重新从 text 或 context_label 逐字复制；两个字段分别引用，放在不同的 evidence 项。",
            query, schema, replace(config, call_budget=1, max_retries=0),
        )
    except PolicyEvidenceError as exc:
        if exc.code == "AUTH_REQUIRED":
            raise
        return int(exc.details.get("attempts", 0))

    if set(parsed) == {"assessments"} and isinstance(parsed["assessments"], list):
        replacements, _ = _index_model_rows(parsed, affected, [])
        for cid, row in replacements.items():
            assessment = assess(cid, row)
            if not assessment["error_codes"] and any(
                evidence["grounding_status"] == "verified" for evidence in assessment["evidence"]
            ):
                rows[cid] = row
    return metadata["attempts"]


def _assess_consistency(
    criterion: Mapping[str, Any],
    first: Mapping[str, Any],
    second: Mapping[str, Any],
    *,
    segmented: Mapping[str, Any],
    mode: str,
    v2_rules: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    first_result, second_result = first["criterion_result"], second["criterion_result"]
    first_strength, second_strength = first["evidence_status"], second["evidence_status"]
    result, strength = first_result, first_strength
    conflicts = []
    if first_result != second_result:
        result = "unknown"
        strength = "none" if first_strength == second_strength == "none" else "partial"
        conflicts.append("model_result_disagreement")
    elif first_strength != second_strength:
        strength = "partial"
    if first_strength != second_strength:
        conflicts.append("model_evidence_strength_disagreement")

    selected = first if first["evidence"] or not second["evidence"] else second

    # Verify both sets of quotes independently. Never combine their quotes to meet
    # a criterion (such as a duration threshold) that neither pass supports alone.
    grounded = [
        build_criterion_assessment(
            criterion, row, segmented_resume=segmented, mode=mode,
            consistency_result=mode == "ternary",
            v2_rules=v2_rules,
        )
        for row in (first, second)
    ]
    assessment = next((row for row in grounded if row["error_codes"]), None)
    if assessment is not None:
        assessment.update(criterion_result="unknown", evidence_status=None)
    else:
        if result == "satisfied" and any(row["criterion_result"] != "satisfied" for row in grounded):
            assessment = next(row for row in grounded if row["criterion_result"] != "satisfied")
        elif conflicts:
            def _pass_label(row: Mapping[str, Any]) -> str:
                res = str(row.get("criterion_result") or "")
                ev = str(row.get("evidence_status") or "")
                if res == "satisfied":
                    return "满足"
                if res == "not_satisfied":
                    return "不满足"
                return "部分匹配" if ev == "partial" else "未提及"

            s1 = str(first.get("reasoning_summary") or "").strip()
            s2 = str(second.get("reasoning_summary") or "").strip()
            p1 = f"①{_pass_label(first)}" + (f"（{s1}）" if s1 else "")
            p2 = f"②{_pass_label(second)}" + (f"（{s2}）" if s2 else "")
            conflict_summary = f"两次独立核验存在分歧：{p1}；{p2}"
            assessment = build_criterion_assessment(
                criterion,
                {**selected, "criterion_result": result, "evidence_status": strength, "reasoning_summary": conflict_summary},
                segmented_resume=segmented, mode=mode, consistency_result=True,
                v2_rules=v2_rules,
            )
        else:
            assessment = grounded[0]
    if conflicts:
        assessment["needs_review"] = True
        assessment["review_reasons"].extend(conflicts)
    if all("invalid_assessment_fields" not in row["review_reasons"] for row in grounded):
        assessment["verification"] = [
            {"criterion_result": row["criterion_result"], "evidence_status": row["evidence_status"]}
            for row in (first, second)
        ]
    return assessment


def review_document(
    policy_snapshot: Mapping[str, Any],
    document: Mapping[str, Any],
    *,
    model: StructuredModel | None = None,
    config: RunConfig | None = None,
    mode: str = "ternary",
    allow_full_policy: bool = False,
    run_id: str | None = None,
    request_limit: int | None = None,
    review_kind: str | None = None,
) -> dict[str, Any]:
    """对照已冻结 Policy 对单份已授权简历执行全文证据核验（§8.1 / §10）。"""
    # 1. 强制校验冻结 Policy 快照（未冻结或被篡改直接抛出异常）
    valid_policy = validate_policy_snapshot(policy_snapshot, allow_full_policy=allow_full_policy)
    is_v2 = valid_policy["schema_version"] == POLICY_V2_SCHEMA_VERSION
    if mode not in REVIEW_MODES:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"mode 必须为 binary 或 ternary，当前: {mode!r}")

    prompt_version, task_prompt = review_prompt_for_mode(mode)
    cfg = config or RunConfig(
        provider_id=getattr(model, "provider_id", "offline") if model is not None else "offline",
        model_id=getattr(model, "model_id", "offline") if model is not None else "offline",
        model_version=getattr(model, "model_version", None) if model is not None else None,
        prompt_version=prompt_version,
        schema_version=REVIEW_REPORT_SCHEMA_VERSION,
        mode=mode,
    )
    if is_v2:
        require_v2_review_kind(valid_policy, review_kind)
        cfg = v2_review_config(cfg, mode)
        prompt_version, task_prompt = cfg.prompt_version, v2_review_task(valid_policy)
    elif cfg.verification_passes is None:
        cfg = replace(cfg, verification_passes=2)
    if cfg.mode is not None and cfg.mode != mode:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"RunConfig.mode ({cfg.mode}) 与参数 mode ({mode}) 不一致")

    started = monotonic()
    run_id = generate_opaque_id("RUN") if run_id is None else validate_opaque_id(run_id, "run_id")

    # 2. 校验文档授权与解析自然段
    try:
        segmented, doc_ref, warnings = _prepare_document(document, track_incomplete=allow_full_policy or is_v2)
    except PolicyEvidenceError as exc:
        if exc.code == "AUTH_REQUIRED":
            raise
        # 空文档或不可解析文档返回显式 invalid_input 报告，不静默丢弃判据
        doc_id = str(document.get("document_id") or "DOC-INVALID") if isinstance(document, Mapping) else "DOC-INVALID"
        assessments = _unprocessed_assessments(
            valid_policy["criteria"],
            error_code=exc.code,
            reason="document_input_invalid",
        )
        return build_review_report(
            run_id=run_id,
            policy_snapshot=valid_policy,
            document_ref={"document_id": doc_id, "source_sha256": None, "source_kind": None},
            mode=mode,
            assessments=assessments,
            execution={
                "provider": cfg.provider_id,
                "model_id": cfg.model_id,
                "model_version": cfg.model_version,
                "prompt_version": prompt_version,
                "config_sha256": cfg.config_sha256(),
                "cache_hit": False,
                "attempts": 0,
                "network_requests": 0,
                "input_tokens": None,
                "output_tokens": None,
                "elapsed_ms": round((monotonic() - started) * 1000, 1),
            },
            warnings=[],
            errors=[{"code": exc.code, "message": exc.message}],
            invalid_input=True,
        )

    evidence_criteria = [criterion for criterion in valid_policy["criteria"] if _uses_resume(criterion)]
    if not evidence_criteria:
        return build_review_report(
            run_id=run_id, policy_snapshot=valid_policy, document_ref=doc_ref, mode=mode,
            assessments=[_interview_assessment(criterion) for criterion in valid_policy["criteria"]],
            execution={
                "provider": cfg.provider_id,
                "model_id": cfg.model_id,
                "model_version": cfg.model_version,
                "prompt_version": prompt_version,
                "config_sha256": cfg.config_sha256(),
                "cache_hit": False,
                "attempts": 0,
                "network_requests": 0,
                "input_tokens": None,
                "output_tokens": None,
                "elapsed_ms": round((monotonic() - started) * 1000, 1),
            },
            warnings=warnings, errors=[],
        )

    # 3. 构造 B3 精简送模 payload（输入端保留结构化核心规则，去掉冗长合成长例；不含工具/DB权限/敏感元数据）
    rules = v2_grounding_rules(valid_policy) if is_v2 else {}
    payload = {
        "policy_id": valid_policy["policy_id"],
        "policy_version": valid_policy["version"],
        "mode": mode,
        "reference_date": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d"),
        "criteria": [
            project_v2_criterion(c, rules[c["criterion_id"]]) if is_v2 else {
                "criterion_id": c["criterion_id"],
                "name": c["name"],
                "dimension": c["dimension"],
                "definition": c["definition"],
                "action": c["action"],
                "object": c["object"],
                "qualifiers": c["qualifiers"],
                "minimum_experience_months": minimum_experience_months(c),
                "evidence_standard": {
                    "required_facts": c["evidence_standard"]["required_facts"],
                    "allowed_evidence_kinds": c["evidence_standard"]["allowed_evidence_kinds"],
                    "direct_rule": c["evidence_standard"]["direct_rule"],
                    "partial_rule": c["evidence_standard"]["partial_rule"],
                    "contradiction_rule": c["evidence_standard"]["contradiction_rule"],
                },
            }
            for c in evidence_criteria
        ],
        "segments": [
            {
                "source_id": seg["segment_id"],
                "section": seg["section"],
                "context_label": normalize_source_text(seg["context_label"]) if seg.get("context_label") else None,
                "text": normalize_source_text(seg["text"]),
                "experience_id": seg.get("experience_id"),
                "segment_kind": seg.get("segment_kind", "body"),
            }
            for seg in segmented["segments"]
        ],
    }
    if is_v2:
        resume_ids = {criterion["criterion_id"] for criterion in evidence_criteria}
        payload["groups"] = [
            {key: group[key] for key in ("group_id", "operator", "criterion_ids")}
            for group in valid_policy["groups"] if resume_ids.intersection(group["criterion_ids"])
        ]

    # 联网调用双重授权与 PII 边界检查
    uses_network = getattr(model, "uses_network", None) if model is not None else False
    if uses_network is True:
        if document.get("authorized_for_network") is not True:
            raise PolicyEvidenceError("AUTH_REQUIRED", f"文档 {doc_ref['document_id']} 未获得联网送模授权 (authorized_for_network!=True)")
        if not cfg.network_authorized or not cfg.text_authorized:
            raise PolicyEvidenceError("AUTH_REQUIRED", "联网核验需要 RunConfig.network_authorized=True 且 text_authorized=True")
        if document.get("redacted") is not True:
            raise PolicyEvidenceError("AUTH_REQUIRED", "联网核验仅接受已明确标记脱敏的文档 (redacted=True)")
        # 证据 ID 和经历 ID 由分段器生成，哈希里的数字可能碰巧符合手机号格式。
        scan_payload = {
            **payload,
            "segments": [
                {key: value for key, value in segment.items() if key not in ("source_id", "experience_id")}
                for segment in payload["segments"]
            ],
        }
        if contains_sensitive_text(segmented.get("raw_text") or "") or contains_sensitive_text(canonical_json(scan_payload)):
            raise PolicyEvidenceError("AUTH_REQUIRED", "检测到未脱敏个人联系或身份信息，已阻断联网送模")

    # Run each pass with the original payload and schema. The model boundary
    # copies both for each attempt, so no previous output can enter the next request.
    prev_calls = len(provider_calls(model)) if model is not None else 0
    errors: list[dict[str, Any]] = []
    model_schema = review_schema_for_mode(mode)
    attempts = 0
    started_passes = 0
    passes = []
    allowed_cids = {c["criterion_id"] for c in evidence_criteria}
    request_budget = min(cfg.request_budget, request_limit) if request_limit is not None else cfg.request_budget
    failed_reason = None

    for pass_index in range(cfg.verification_passes):
        remaining_passes = cfg.verification_passes - pass_index - 1
        try:
            if request_budget - attempts <= remaining_passes:
                raise PolicyEvidenceError("INPUT_BUDGET_EXCEEDED", "调用预算不足，无法完成证据核验")
            parsed, call_meta = invoke_structured_model(
                model, task_prompt, payload, model_schema,
                replace(cfg, call_budget=request_budget - attempts - remaining_passes),
            )
            attempts += call_meta["attempts"]
            started_passes += 1
            if set(parsed) != {"assessments"} or not isinstance(parsed["assessments"], list):
                failed_reason = "invalid_model_top_level_structure"
                raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", "模型响应缺少合法 assessments 数组")
        except PolicyEvidenceError as exc:
            if exc.code == "AUTH_REQUIRED":
                raise
            failed_attempts = int(exc.details.get("attempts", 0))
            attempts += failed_attempts
            started_passes += bool(failed_attempts)
            failed_reason = failed_reason or f"model_call_failed:{exc.code}"
            error = {"code": exc.code, "message": exc.message}
            if cfg.verification_passes == 2:
                error["verification_pass"] = pass_index + 1
            errors.append(error)
            break
        passes.append(_index_model_rows(parsed, allowed_cids, errors))

    if is_v2 and failed_reason is None and attempts < request_budget:
        criteria_by_id = {criterion["criterion_id"]: criterion for criterion in evidence_criteria}
        for rows, _ in passes:
            if attempts >= request_budget:
                break
            used = _recheck_invalid_quotes(
                rows, criteria=criteria_by_id, rules=rules, segmented=segmented, mode=mode,
                model=model, task=task_prompt, payload=payload, schema=model_schema, config=cfg,
            )
            if used and "quote_recheck_attempted" not in warnings:
                warnings.append("quote_recheck_attempted")
            attempts += used

    in_tok, out_tok, net_reqs = _extract_delta_usage(model, prev_calls) if model is not None else (None, None, 0)
    assessments: list[dict[str, Any]] = []
    if failed_reason is not None:
        assessments = _unprocessed_assessments(
            valid_policy["criteria"], error_code=errors[-1]["code"], reason=failed_reason, segmented_resume=segmented,
        )
    else:
        issue_reasons = {
            "DUPLICATE_CRITERION": "duplicate_criterion_in_model_output",
            "MODEL_INVALID_OUTPUT": "invalid_assessment_fields",
            "MISSING_CRITERION": "missing_from_model_output",
        }
        for crit in valid_policy["criteria"]:
            cid = crit["criterion_id"]
            if not _uses_resume(crit):
                assessments.append(_interview_assessment(crit))
                continue
            issue = next((issues[cid] for _, issues in passes if cid in issues), None)
            if issue is None and any(cid not in rows for rows, _ in passes):
                issue = "MISSING_CRITERION"
            if issue is not None:
                assessments.append(build_criterion_assessment(
                    crit, None, segmented_resume=segmented,
                    processing_override="unprocessed" if issue == "MISSING_CRITERION" else "failed",
                    override_error_code=issue, override_reason=issue_reasons[issue],
                ))
                continue
            rows = [by_cid[cid] for by_cid, _ in passes]
            if len(rows) == 2:
                assessments.append(_assess_consistency(
                    crit, *rows, segmented=segmented, mode=mode, v2_rules=rules.get(cid),
                ))
            else:
                assessments.append(build_criterion_assessment(
                    crit, rows[0], segmented_resume=segmented, mode=mode, v2_rules=rules.get(cid),
                ))

    if (allow_full_policy or is_v2) and "document_source_incomplete" in warnings:
        errors.append({"code": "SOURCE_INVALID", "message": "部分原文无法读取，不能视为已完成全文核验"})
        for assessment in assessments:
            if assessment["processing_status"] == "processed" and assessment["evidence_status"] == "none":
                assessment.update(
                    processing_status="partial", evidence_status=None, reasoning_summary="",
                    needs_review=True, review_reasons=["document_source_incomplete"], error_codes=["SOURCE_INVALID"],
                )

    return build_review_report(
        run_id=run_id,
        policy_snapshot=valid_policy,
        document_ref=doc_ref,
        mode=mode,
        assessments=assessments,
        execution={
            "provider": cfg.provider_id,
            "model_id": cfg.model_id,
            "model_version": cfg.model_version,
            "prompt_version": prompt_version,
            "config_sha256": cfg.config_sha256(),
            "cache_hit": False,
            "attempts": attempts,
            **({
                "verification_passes_completed": len(passes),
                "retries": attempts - started_passes,
            } if cfg.verification_passes == 2 else {}),
            "network_requests": net_reqs,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "elapsed_ms": round((monotonic() - started) * 1000, 1),
        },
        warnings=warnings,
        errors=errors,
    )


def review_documents(
    policy_snapshot: Mapping[str, Any],
    documents: Sequence[Mapping[str, Any]],
    *,
    model: StructuredModel | None = None,
    config: RunConfig | None = None,
    mode: str = "ternary",
    batch_call_budget: int | None = None,
    review_kind: str | None = None,
) -> dict[str, Any]:
    """顺序核验多份简历：Policy 无效整批拒绝，单份失败严格隔离，双层预算控制（§8.2 / §10）。"""
    # 若 Policy 无效，整批直接拒绝，不生成任何假报告
    valid_policy = validate_policy_snapshot(policy_snapshot, allow_full_policy=False)
    is_v2 = valid_policy["schema_version"] == POLICY_V2_SCHEMA_VERSION
    if mode not in REVIEW_MODES:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"mode 必须为 binary 或 ternary，当前: {mode!r}")
    if batch_call_budget is not None and (type(batch_call_budget) is not int or batch_call_budget < 0):
        raise PolicyEvidenceError("SCHEMA_INVALID", "batch_call_budget 必须为 null 或 >= 0 的整数")

    prompt_version, _ = review_prompt_for_mode(mode)
    base_cfg = config or RunConfig(
        provider_id=getattr(model, "provider_id", "offline") if model is not None else "offline",
        model_id=getattr(model, "model_id", "offline") if model is not None else "offline",
        model_version=getattr(model, "model_version", None) if model is not None else None,
        prompt_version=prompt_version,
        schema_version=REVIEW_REPORT_SCHEMA_VERSION,
        mode=mode,
    )

    if is_v2:
        require_v2_review_kind(valid_policy, review_kind)
        v2_review_task(valid_policy)  # Reject an unbound guideline before processing any document.
        base_cfg = v2_review_config(base_cfg, mode)
        prompt_version = V2_REVIEW_PROMPT_VERSION
    elif base_cfg.verification_passes is None:
        base_cfg = replace(base_cfg, verification_passes=2)

    started = monotonic()
    batch_id = generate_opaque_id("BAT")
    items: list[dict[str, Any]] = []
    remaining_budget = batch_call_budget
    total_attempts = 0
    total_network_requests = 0
    in_tokens_all: list[int | None] = []
    out_tokens_all: list[int | None] = []

    for idx, doc in enumerate(documents):
        doc_id = str(doc.get("document_id") or f"DOC-IDX-{idx}") if isinstance(doc, Mapping) else f"DOC-IDX-{idx}"
        item_cfg = base_cfg
        if remaining_budget is not None:
            item_cfg = replace(base_cfg, call_budget=min(base_cfg.request_budget, remaining_budget))

        try:
            report = review_document(
                valid_policy,
                doc,
                model=model,
                config=item_cfg,
                mode=mode,
                review_kind=review_kind,
            )
        except PolicyEvidenceError as exc:
            # 单份文档授权或输入错误在批量内隔离记录，不影响其他合规文档
            items.append({
                "input_index": idx,
                "document_id": doc_id,
                "status": "invalid_input" if exc.code in ("SOURCE_INVALID", "DOCUMENT_EMPTY") else "failed",
                "report": None,
                "error": {"code": exc.code, "message": exc.message},
            })
            continue

        attempts = report["execution"]["attempts"]
        total_attempts += attempts
        total_network_requests += report["execution"]["network_requests"]
        if remaining_budget is not None:
            remaining_budget = max(0, remaining_budget - attempts)
        if attempts > 0:
            in_tokens_all.append(report["execution"]["input_tokens"])
            out_tokens_all.append(report["execution"]["output_tokens"])

        items.append({
            "input_index": idx,
            "document_id": report["document_ref"]["document_id"],
            "status": report["status"],
            "report": report,
            "error": report["errors"][0] if report["errors"] and report["status"] in ("failed", "invalid_input") else None,
        })

    agg_in = sum(in_tokens_all) if in_tokens_all and all(type(v) is int for v in in_tokens_all) else None
    agg_out = sum(out_tokens_all) if out_tokens_all and all(type(v) is int for v in out_tokens_all) else None

    return build_batch_report(
        batch_id=batch_id,
        policy_snapshot=valid_policy,
        mode=mode,
        items=items,
        execution={
            "provider": base_cfg.provider_id,
            "model_id": base_cfg.model_id,
            "prompt_version": prompt_version,
            "batch_call_budget": batch_call_budget,
            "total_attempts": total_attempts,
            "total_network_requests": total_network_requests,
            "input_tokens": agg_in,
            "output_tokens": agg_out,
            "elapsed_ms": round((monotonic() - started) * 1000, 1),
        },
    )
