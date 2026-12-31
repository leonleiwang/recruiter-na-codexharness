"""Versioned B3 projection and reporting metadata for Policy 2.0."""

from dataclasses import replace

from .config import RunConfig
from .contracts import PolicyEvidenceError
from .evidence_guidelines import load_evidence_guidelines
from .experience import minimum_experience_months
from .policy_v2 import REVIEW_KINDS

V2_REVIEW_PROMPT_VERSION = "review-b3-policy-v2/1.2"
V2_REVIEW_REPORT_SCHEMA_VERSION = "match-policy-evidence/1.3"
V2_BATCH_REPORT_SCHEMA_VERSION = "match-policy-evidence-batch/1.1"

# Output constraints from the old B3 task. General rules are supplied only by
# the bound guidelines, while the model response schema is exactly the old one.
_TASK = (
    "逐条核验输入的简历判据。每个 criterion_id 恰好返回一条结果，只返回严格 JSON。"
    "每条 quote 必须逐字复制同一 source_id 下单个字段里的连续子串。"
    "text 与 context_label 是独立字段；正文引文只复制 text 内的内容，需要引用标题时从 context_label 单独取一条。"
    "若标题和正文都必要，分别返回两条 {source_id, quote}；不要拼接字段、段落或不连续短语，也不要改写标点。"
    "返回前检查每条 quote 都完整出现在所选字段中；没有可引用的准确原文时按证据缺口处理。"
    "satisfied + confirmed 表示直接支撑；not_satisfied + confirmed 表示明确反证；"
    "unknown + partial 表示部分支撑或正反冲突；unknown + none 表示无证据，evidence 必须为空。"
    "有 minimum_experience_months 且没有汇总年限时，引齐职责和对应 experience_date。"
    "简历中出现‘至今/目前/present’等当前时间表述时，若括号内已标明截止/毕业年月（如‘2020.09-至今(2026.06)’），以括号内年月截止计算；否则以输入中的 reference_date 为基准日期计算，且不得用‘至今’推算覆盖简历中更短的明确年限自述（如‘1年半经验’‘工作经验：1年’）。"
    "先对照 evidence_standard.required_facts 与 partial_rule 逐项核对，再填写 criterion_result 与 evidence_status；若 reasoning_summary 中已指出未达门槛、缺必需要素或应为部分支撑，严禁输出 satisfied + confirmed。"
    "组合是原文逻辑上下文，只对 criteria 列表中的单项返回结果。\n"
)


def v2_review_config(config: RunConfig, mode: str) -> RunConfig:
    if mode != "ternary" or config.mode not in (None, "ternary") or config.verification_passes not in (None, 1, 2):
        raise PolicyEvidenceError("SCHEMA_INVALID", "Policy 2.0 使用 B3 三级证据，核验次数须为 1 或 2")
    passes = config.verification_passes if config.verification_passes is not None else 1
    return replace(config, prompt_version=V2_REVIEW_PROMPT_VERSION, schema_version=V2_REVIEW_REPORT_SCHEMA_VERSION,
                   verification_passes=passes, mode="ternary")


def v2_review_task(policy) -> str:
    return _TASK + load_evidence_guidelines(policy["evidence_guidelines_ref"])


def require_v2_review_kind(policy, review_kind: str | None) -> None:
    purpose = "developer_experiment" if review_kind is None else review_kind
    if purpose not in REVIEW_KINDS or policy["approval"]["review_kind"] != purpose:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "Policy 2.0 的已冻结复核用途与本次 B3 核验用途不一致")


def v2_grounding_rules(policy) -> dict:
    bases = {row["criterion_id"]: row for row in policy["build_provenance"]["criterion_basis"]}
    groups = {row["group_id"]: row for row in policy["groups"]}
    red_ids = set(policy["red_line_ids"])
    rules = {}
    for criterion in policy["criteria"]:
        cid = criterion["criterion_id"]
        practice = bases[cid]["requirement_kind"] == "work_experience"
        threshold = None
        if cid not in red_ids:
            group = groups.get(criterion["group_id"])
            shared = group["source_refs"] if group and (practice or criterion["dimension"] == "experience") else []
            threshold = minimum_experience_months({**criterion, "source_refs": criterion["source_refs"] + shared})
        rules[cid] = {"practice_required": practice, "experience_threshold": threshold, "prohibited_fact": cid in red_ids}
    return rules


def project_v2_criterion(criterion, rules) -> dict:
    return {
        **{key: criterion[key] for key in ("criterion_id", "definition", "verification_methods", "evidence_standard")},
        "prohibited_fact": rules["prohibited_fact"],
        "minimum_experience_months": rules["experience_threshold"],
    }


def v2_criterion_metadata(criterion, hard_ids, red_ids) -> dict:
    cid = criterion["criterion_id"]
    return {"verification_methods": list(criterion["verification_methods"]),
            "hard_filter": cid in hard_ids, "prohibited_fact": cid in red_ids}


def decorate_v2_assessment(row: dict, criterion, hard_ids, red_ids) -> None:
    row.update(v2_criterion_metadata(criterion, hard_ids, red_ids))
    processing = row["processing_status"]
    row["channel_status"] = {method: processing if method == "resume" else "pending"
                             for method in row["verification_methods"]}
    reasons = row["review_reasons"]
    pending_codes = {"interview": "interview_verification_required", "document": "document_verification_required"}
    pending = [pending_codes[method] for method, status in row["channel_status"].items() if status == "pending"]
    if pending:
        row["needs_review"] = True
        row["review_reasons"] = [reason for reason in reasons if reason != "resume_verification_not_applicable"]
        row["review_reasons"].extend(reason for reason in pending if reason not in row["review_reasons"])

    if not row["prohibited_fact"]:
        return
    if processing == "not_applicable":
        state = "pending_verification"
    elif processing != "processed":
        state = "technical_incomplete"
    elif row["evidence_status"] == "confirmed" and row["criterion_result"] == "satisfied":
        state = "fact_supported"
        row["needs_review"] = True
        row["review_reasons"].append("prohibited_fact_supported")
    elif row["evidence_status"] == "confirmed" and row["criterion_result"] == "not_satisfied":
        state = "fact_contradicted"
        row["review_reasons"] = [reason for reason in row["review_reasons"] if reason != "explicit_contradiction"]
        row["needs_review"] = bool(row["review_reasons"])
    else:
        state = "unconfirmed"
    row["red_line_state"] = state
