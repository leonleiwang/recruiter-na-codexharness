"""结构化分层证据报告与批量报告生成（§8.2 · 确定性程序，不调用模型）。

核心原则：
1. 仅输出逐判据证据、不确定性、待核实项与分组事实计数；
2. 绝不输出候选人综合得分、虚假百分比、自动排序或录用/淘汰建议；
3. usage 缺失填 null，不填 0 伪造。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from .contracts import (
    BATCH_REPORT_SCHEMA_VERSION,
    DECISION_MODES,
    LEVELS,
    POLICY_V2_SCHEMA_VERSION,
    REVIEW_REPORT_SCHEMA_VERSION,
)
from .policy_v2 import VERIFICATION_METHODS
from .policy_v2_runtime import V2_BATCH_REPORT_SCHEMA_VERSION, V2_REVIEW_REPORT_SCHEMA_VERSION, decorate_v2_assessment


def summarize_assessments(assessments: Sequence[Mapping[str, Any]], *, policy_v2: bool = False) -> dict[str, Any]:
    """按处理状态、level、decision_mode 生成纯事实计数汇总（无综合分、无百分比）。"""
    counts = {
        "processed": 0,
        "partial": 0,
        "failed": 0,
        "unprocessed": 0,
        "not_applicable": 0,
    }
    by_level: dict[str, dict[str, int]] = {
        lvl: {
            "total": 0,
            "needs_review": 0,
            "satisfied": 0,
            "not_satisfied": 0,
            "conflicting": 0,
            "unknown": 0,
        }
        for lvl in LEVELS
    }
    by_mode: dict[str, dict[str, int]] = {
        mode: {"total": 0, "needs_review": 0}
        for mode in DECISION_MODES
    }

    for row in assessments:
        pstat = row["processing_status"]
        if pstat in counts:
            counts[pstat] += 1

        lvl = row["level"]
        if lvl in by_level:
            by_level[lvl]["total"] += 1
            if row["needs_review"]:
                by_level[lvl]["needs_review"] += 1
            res = row["criterion_result"]
            if res in by_level[lvl]:
                by_level[lvl][res] += 1

        dmode = row.get("decision_mode")
        if dmode in by_mode:
            by_mode[dmode]["total"] += 1
            if row["needs_review"]:
                by_mode[dmode]["needs_review"] += 1

    return {
        "criteria_total": len(assessments),
        **counts,
        "by_level": by_level,
        **({"by_channel": {
            method: {
                "total": sum(method in row["channel_status"] for row in assessments),
                "pending": sum(row["channel_status"].get(method) == "pending" for row in assessments),
            } for method in VERIFICATION_METHODS
        }} if policy_v2 else {"by_mode": by_mode}),
    }


def determine_report_status(
    assessments: Sequence[Mapping[str, Any]],
    errors: Sequence[Mapping[str, Any]],
    *,
    invalid_input: bool = False,
) -> str:
    """确定报告整体技术状态：complete 仅指全部处理完成，不代表全部满足。"""
    if invalid_input:
        return "invalid_input"
    if not assessments:
        return "failed"
    statuses = [row["processing_status"] for row in assessments]
    if all(s in ("processed", "not_applicable") for s in statuses) and not errors:
        return "complete"
    if any(s in ("processed", "partial") for s in statuses):
        return "partial"
    return "failed"


def build_review_report(
    *,
    run_id: str,
    policy_snapshot: Mapping[str, Any],
    document_ref: Mapping[str, Any],
    mode: str,
    assessments: list[dict[str, Any]],
    execution: dict[str, Any],
    warnings: list[str],
    errors: list[dict[str, Any]],
    invalid_input: bool = False,
) -> dict[str, Any]:
    """构建单份简历证据报告。"""
    is_v2 = policy_snapshot.get("schema_version") == POLICY_V2_SCHEMA_VERSION
    if is_v2:
        criteria = {criterion["criterion_id"]: criterion for criterion in policy_snapshot["criteria"]}
        hard_ids, red_ids = set(policy_snapshot["hard_filter_ids"]), set(policy_snapshot["red_line_ids"])
        for row in assessments:
            decorate_v2_assessment(row, criteria[row["criterion_id"]], hard_ids, red_ids)
        execution = {**execution,
                     "verification_passes": execution.get("verification_passes_completed") or execution.get("verification_passes") or 1,
                     "background_included": False,
                     "evidence_guidelines_ref": policy_snapshot["evidence_guidelines_ref"]}
    status = determine_report_status(assessments, errors, invalid_input=invalid_input)
    summary = summarize_assessments(assessments, policy_v2=is_v2)
    return {
        "schema_version": V2_REVIEW_REPORT_SCHEMA_VERSION if is_v2 else REVIEW_REPORT_SCHEMA_VERSION,
        **({"policy_schema_version": POLICY_V2_SCHEMA_VERSION,
            "policy_review_kind": policy_snapshot["approval"]["review_kind"]} if is_v2 else {}),
        "run_id": run_id,
        "policy_ref": {
            "policy_id": policy_snapshot["policy_id"],
            "version": policy_snapshot["version"],
            "snapshot_sha256": policy_snapshot["snapshot_sha256"],
        },
        "document_ref": {
            "document_id": document_ref["document_id"],
            "source_sha256": document_ref["source_sha256"],
            "source_kind": document_ref["source_kind"],
        },
        "mode": mode,
        "status": status,
        "assessments": assessments,
        "groups": deepcopy(policy_snapshot.get("groups", [])),
        "summary": summary,
        "execution": execution,
        "warnings": list(dict.fromkeys(warnings)),
        "errors": list(errors),
    }


def build_batch_report(
    *,
    batch_id: str,
    policy_snapshot: Mapping[str, Any],
    mode: str,
    items: list[dict[str, Any]],
    execution: dict[str, Any],
) -> dict[str, Any]:
    """构建符合 match-policy-evidence-batch/1.0 契约的批量证据报告（顺序稳定、失败隔离）。"""
    counts = {"complete": 0, "partial": 0, "failed": 0, "invalid_input": 0}
    for item in items:
        st = item["status"]
        if st in counts:
            counts[st] += 1

    if not items:
        batch_status = "complete"
    elif counts["complete"] == len(items):
        batch_status = "complete"
    elif counts["complete"] > 0 or counts["partial"] > 0:
        batch_status = "partial"
    else:
        batch_status = "failed"

    is_v2 = policy_snapshot.get("schema_version") == POLICY_V2_SCHEMA_VERSION
    return {
        "schema_version": V2_BATCH_REPORT_SCHEMA_VERSION if is_v2 else BATCH_REPORT_SCHEMA_VERSION,
        **({"policy_schema_version": POLICY_V2_SCHEMA_VERSION,
            "policy_review_kind": policy_snapshot["approval"]["review_kind"]} if is_v2 else {}),
        "batch_id": batch_id,
        "policy_ref": {
            "policy_id": policy_snapshot["policy_id"],
            "version": policy_snapshot["version"],
            "snapshot_sha256": policy_snapshot["snapshot_sha256"],
        },
        "mode": mode,
        "status": batch_status,
        "items": items,
        "summary": {
            "documents_total": len(items),
            **counts,
        },
        "execution": execution,
    }
