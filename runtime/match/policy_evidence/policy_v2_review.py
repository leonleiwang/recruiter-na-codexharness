"""Policy 2.0 review binding, revisions and deterministic snapshot assembly."""

from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from typing import Any

from .contracts import (
    POLICY_V2_SCHEMA_VERSION, PolicyEvidenceError, _is_placeholder_text, _require_enum, _require_mapping,
    _require_non_empty_str, _require_rfc3339, _require_sha256, _require_str_list, compute_draft_hash,
    compute_snapshot_hash, generate_opaque_id, sha256_json, validate_criterion_group, validate_opaque_id,
    validate_source_document,
)
from .evidence_guidelines import load_evidence_guidelines
from .policy_v2 import (
    REVIEW_KINDS, _PROVENANCE_V2_FIELDS, _PROVENANCE_KEYS, _array, _criterion, _object, _refs,
    _validate_provenance, _verified_ir_header, validate_policy_v2_snapshot,
)
from .policy_v2_issues import issue_counts

DRAFT_SCHEMA = "match-policy-draft/2.0"
REVIEW_SCHEMA = "match-policy-review/2.0"
_DRAFT_FIELDS = (
    "schema_version", "target_schema_version", "draft_id", "policy_id", "base_version", "role_id",
    "role_name", "profile_id", "department", "sources", "state", "evidence_guidelines_ref",
    "build_provenance", "proposed_criteria", "proposed_description", "proposed_business_challenge",
    "proposed_groups", "proposed_hard_filter_ids", "proposed_red_line_ids", "proposed_exclusions", "issues", "draft_sha256",
)
_BINDING = ("policy_id", "draft_id", "draft_sha256", "jd_ir_ref", "evidence_guidelines_ref", "validation_sha256")
_PHASE_FIELDS = ("prompt_version", "prompt_sha256", "config_sha256", "response_sha256")
_SECTIONS = ("description", "business_challenge", "hard_filter_ids", "red_line_ids")
_EDITABLE = tuple(field for field in _DRAFT_FIELDS if field.startswith("proposed_")) + ("criterion_basis", "group_basis")


def _human(value: Any, label: str) -> str:
    text = _require_non_empty_str(value, label, code="REVIEW_INCOMPLETE")
    if _is_placeholder_text(text):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label} 需要真实人工记录")
    return text


def _timestamp(value, label):
    _require_rfc3339(value, label, code="REVIEW_INCOMPLETE")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label} 不是有效的日期时间") from None


def _indexed(rows: Any, field: str, label: str) -> dict:
    indexed = {}
    for item in _array(rows, label):
        row = _require_mapping(item, label)
        key = validate_opaque_id(row.get(field), f"{label}.{field}")
        if key in indexed:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 包含重复 ID: {key}")
        indexed[key] = row
    return indexed


def _background(draft) -> dict:
    description = draft["proposed_description"]
    challenges = _array(draft["proposed_business_challenge"], "proposed_business_challenge")
    return {
        "description": description["source_refs"] if description is not None else [],
        "business_challenge": [row["source_refs"] for row in challenges],
    }


def _validate_proposals(draft, sources, ir) -> dict:
    criteria = _indexed(draft["proposed_criteria"], "criterion_id", "proposed_criteria")
    for cid, row in criteria.items():
        _criterion(row, sources, f"criterion {cid}", frozen=False)
    groups = _indexed(draft["proposed_groups"], "group_id", "proposed_groups")
    memberships = {}
    for gid, row in groups.items():
        group = validate_criterion_group(row, sources, set(criteria), frozen=True, label=f"group {gid}")
        for cid in group["criterion_ids"]:
            if cid in memberships:
                raise PolicyEvidenceError("UNRESOLVED_GROUP", "同一判据不能加入多个组合")
            memberships[cid] = gid
    if any(row["group_id"] != memberships.get(cid) for cid, row in criteria.items()):
        raise PolicyEvidenceError("UNRESOLVED_GROUP", "判据 group_id 与组合成员不一致")

    hard = _require_str_list(draft["proposed_hard_filter_ids"], "proposed_hard_filter_ids")
    red = _require_str_list(draft["proposed_red_line_ids"], "proposed_red_line_ids")
    if (len(set(hard)) != len(hard) or len(set(red)) != len(red) or set(hard) & set(red)
            or set(hard + red) - criteria.keys()):
        raise PolicyEvidenceError("SCHEMA_INVALID", "硬条件和红线索引含重复、冲突或未知判据")
    ir_units = _indexed(ir["requirements"], "requirement_id", "JD IR.requirements")

    def proposal(item, label, value_key, *, background=False):
        row = _object(item, (value_key, "source_refs", "requirement_ids"), label)
        _require_non_empty_str(row[value_key], f"{label}.{value_key}")
        refs = _refs(row["source_refs"], sources, f"{label}.source_refs")
        ids = _require_str_list(row["requirement_ids"], f"{label}.requirement_ids", non_empty=True)
        if len(ids) != len(set(ids)) or any(rid not in ir_units for rid in ids):
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 的 JD IR 单元重复或未知")
        for rid in ids:
            unit = ir_units[rid]
            if background and unit["clause_type"] != "background":
                raise PolicyEvidenceError("SOURCE_INVALID", "背景提案只能使用背景原文单元")
            if not all(any(ref["source_id"] == orig["source_id"] and ref["start"] <= orig["start"]
                           and orig["end"] <= ref["end"] for ref in refs) for orig in unit["source_refs"]):
                raise PolicyEvidenceError("SOURCE_INVALID", f"{label} 的引文没有覆盖关联的 JD IR 单元")
        return row

    if draft["proposed_description"] is not None:
        proposal(draft["proposed_description"], "proposed_description", "text", background=True)
    for row in _array(draft["proposed_business_challenge"], "proposed_business_challenge"):
        proposal(row, "business_challenge", "text", background=True)
    exclusions = [proposal(row, "proposed_exclusions", "reason")
                  for row in _array(draft["proposed_exclusions"], "proposed_exclusions")]
    issues = _indexed(draft["issues"], "issue_id", "issues")
    for issue in issues.values():
        _require_enum(issue.get("severity"), ("blocking", "warning"), "issue.severity")
        _require_non_empty_str(issue.get("message"), "issue.message")
        _refs(issue.get("source_refs"), sources, "issue.source_refs", non_empty=False)
        _require_str_list(issue.get("related_ids"), "issue.related_ids")
    for iid, issue in _indexed(ir["issues"], "issue_id", "JD IR.issues").items():
        if issues.get(iid) != issue:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", "草稿遗漏或改写了原始 JD IR 待办")

    return {"criteria": criteria, "groups": groups, "exclusions": exclusions, "issues": issues, "ir_units": ir_units}


def validate_review_bundle(draft: Any, jd_ir: Any, validation: Any) -> dict:
    draft = _object(draft, _DRAFT_FIELDS, "Policy 2.0 draft")
    _require_enum(draft["schema_version"], (DRAFT_SCHEMA,), "draft.schema_version")
    _require_enum(draft["target_schema_version"], (POLICY_V2_SCHEMA_VERSION,), "draft.target_schema_version")
    _require_enum(draft["state"], ("pending_review",), "draft.state")
    for key in ("draft_id", "policy_id", "role_id"):
        validate_opaque_id(draft[key], f"draft.{key}")
    base = draft["base_version"]
    if base is not None and (type(base) is not int or base < 1):
        raise PolicyEvidenceError("SCHEMA_INVALID", "draft.base_version 必须为 null 或正整数")
    _require_sha256(draft["draft_sha256"], "draft.draft_sha256")
    if compute_draft_hash(draft) != draft["draft_sha256"]:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "草稿指纹与内容不一致")
    guideline = _object(draft["evidence_guidelines_ref"], ("version", "sha256"), "evidence_guidelines_ref")
    _require_non_empty_str(guideline["version"], "evidence_guidelines_ref.version")
    _require_sha256(guideline["sha256"], "evidence_guidelines_ref.sha256")
    load_evidence_guidelines(guideline)
    sources = {}
    for item in _array(draft["sources"], "sources", non_empty=True):
        row = validate_source_document(item)
        if row["source_id"] in sources:
            raise PolicyEvidenceError("SOURCE_INVALID", "来源 ID 重复")
        sources[row["source_id"]] = row
    provenance = _require_mapping(draft["build_provenance"], "build_provenance")
    shared = _PROVENANCE_KEYS + _PROVENANCE_V2_FIELDS
    _object(provenance, shared + ("group_basis",) + (("revision_history",) if "revision_history" in provenance else ()),
            "build_provenance")
    ir = _verified_ir_header(provenance, jd_ir)
    validated = _validate_proposals(draft, sources, ir)
    if provenance["background_refs"] != _background(draft) or provenance["ir_issue_resolutions"] != []:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "草稿背景绑定不一致或预填了人工问题结论")
    _validate_provenance({key: provenance[key] for key in shared}, sources, {
        "description": draft["proposed_description"], "business_challenge": draft["proposed_business_challenge"],
    })
    bases = _indexed(provenance["criterion_basis"], "criterion_id", "criterion_basis")
    if bases.keys() != validated["criteria"].keys():
        raise PolicyEvidenceError("SCHEMA_INVALID", "判据与规则依据不一一对应")
    claimed = set()
    for cid, row in bases.items():
        ids = _require_str_list(row.get("requirement_ids"), f"{cid}.requirement_ids", non_empty=True)
        if len(ids) != len(set(ids)) or set(ids) - validated["ir_units"].keys():
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{cid} 的 IR 引用重复或不存在")
        if any(validated["ir_units"][rid]["clause_type"] == "background" for rid in ids):
            raise PolicyEvidenceError("SOURCE_INVALID", f"{cid} 引用了背景 IR 单元")
        claimed.update(ids)
    for proposal in (*validated["exclusions"], *draft["proposed_business_challenge"],
                     *((draft["proposed_description"],) if draft["proposed_description"] is not None else ())):
        if claimed.intersection(proposal["requirement_ids"]):
            raise PolicyEvidenceError("SOURCE_INVALID", "同一 IR 单元不能同时批准为判据、背景或排除")
        claimed.update(proposal["requirement_ids"])
    receipt = _require_mapping(validation, "validation")
    stage = _require_mapping(receipt.get("policy_draft"), "validation.policy_draft")
    if (
        receipt.get("state") != "pending_review" or receipt.get("draft_sha256") != draft["draft_sha256"]
        or receipt.get("jd_ir_ref") != provenance["jd_ir_ref"]
        or receipt.get("criteria_count") != len(validated["criteria"])
        or receipt.get("issues_count") != len(validated["issues"])
        or ("issue_counts" in receipt and receipt["issue_counts"] != issue_counts(list(validated["issues"].values())))
        or receipt.get("jd_ir") != {"status": ir["validation_status"], **ir["build_provenance"]}
        or receipt.get("logical_requests") != ir["build_provenance"]["logical_requests"] + 1
        or stage.get("attempts") != 1
        or any(stage.get(key) != provenance["construction"][key] for key in _PHASE_FIELDS)
    ):
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "构建校验报告与草稿、IR 或第二阶段指纹不一致")
    return {**validated, "sources": sources, "ir_groups": _indexed(ir["logic_groups"], "group_id", "JD IR.logic_groups")}


def _binding(draft, validation) -> dict:
    return {
        **{key: draft[key] for key in ("policy_id", "draft_id", "draft_sha256", "evidence_guidelines_ref")},
        "jd_ir_ref": draft["build_provenance"]["jd_ir_ref"],
        "validation_sha256": sha256_json(validation),
    }


def _review_rows(data) -> dict:
    return {
        "decisions": [{"criterion_id": cid, "action": "pending"} for cid in data["criteria"]],
        "group_decisions": [{"group_id": gid, "action": "pending"} for gid in data["groups"]],
        "section_decisions": {key: "pending" for key in _SECTIONS},
        "exclusion_decisions": [
            {"exclusion_id": generate_opaque_id("EXC", row), "action": "pending"} for row in data["exclusions"]
        ],
    }


def build_v2_review_template(draft, jd_ir, validation, *, review_kind, reviewed_by=None) -> dict:
    data = validate_review_bundle(draft, jd_ir, validation)
    _require_enum(review_kind, REVIEW_KINDS, "review_kind")
    return {
        "schema_version": REVIEW_SCHEMA, **_binding(draft, validation), "review_kind": review_kind,
        "reviewed_by": reviewed_by, "reviewed_at": None, "business_authorization_ref": None,
        "confirmed": False, "confirm_all": False, **_review_rows(data),
        "revision_reason": None, "changes": {},
        "issue_resolutions": [
            {"issue_id": iid, "action": "unresolved", "reason": None} for iid in data["issues"]
        ],
    }


def _check_review(draft, validation, review, kind, data) -> dict:
    _require_enum(kind, REVIEW_KINDS, "冻结用途")
    expected = _review_rows(data)
    binding = _binding(draft, validation)
    keys = ("schema_version", *_BINDING, "review_kind", "reviewed_by", "reviewed_at", "business_authorization_ref",
            "confirmed", "confirm_all", *expected, "issue_resolutions", "revision_reason", "changes")
    review = _object(review, keys, "ReviewDecision 2.0")
    _require_enum(review["schema_version"], (REVIEW_SCHEMA,), "review.schema_version")
    if any(review[key] != val for key, val in binding.items()):
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "JSON 审批绑定的草稿、IR、校验报告或规范已变化")
    if review["review_kind"] != kind:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "复核类型与请求的冻结用途不一致")
    if review["changes"] != {} or review["revision_reason"] is not None:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "JSON 中含未应用的修改，须先生成修订草稿并重新确认")
    _human(review["reviewed_by"], "reviewed_by")
    _timestamp(review["reviewed_at"], "reviewed_at")
    if kind == "business_approval":
        _human(review["business_authorization_ref"], "business_authorization_ref")
    elif review["business_authorization_ref"] is not None:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "实验复核不能绑定正式业务授权记录")
    if review["confirmed"] is not True or type(review["confirm_all"]) is not bool:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "需要真人在 JSON 中明确确认此次复核")
    allowed = ("approve", "pending") if review["confirm_all"] else ("approve",)
    for field, id_key in (("decisions", "criterion_id"), ("group_decisions", "group_id"),
                          ("exclusion_decisions", "exclusion_id")):
        rows = _indexed(review[field], id_key, field)
        if len(expected[field]) != len(rows) or rows.keys() != {row[id_key] for row in expected[field]}:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{field} 没有完整覆盖当前草稿")
        for row in rows.values():
            _object(row, (id_key, "action"), field)
            _require_enum(row["action"], allowed, field, code="REVIEW_INCOMPLETE")
    sections = _object(review["section_decisions"], _SECTIONS, "section_decisions")
    for field, action in sections.items():
        _require_enum(action, allowed, field, code="REVIEW_INCOMPLETE")
    resolutions = _indexed(review["issue_resolutions"], "issue_id", "issue_resolutions")
    if resolutions.keys() != data["issues"].keys():
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "问题处理记录没有完整覆盖当前草稿")
    for iid, row in resolutions.items():
        _object(row, ("issue_id", "action", "reason"), "issue_resolutions")
        _require_enum(row["action"], ("resolve", "unresolved"), "issue_resolution.action")
        if row["action"] == "resolve":
            _human(row["reason"], f"问题 {iid} 的处理说明")
        elif data["issues"][iid]["severity"] == "blocking":
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"阻塞问题 {iid} 尚未解决")
        elif row["reason"] is not None:
            _human(row["reason"], f"问题 {iid} 的备注")
    return review


def _check_group_coverage(draft, data) -> None:
    groups = data["ir_groups"]
    bases = _indexed(draft["build_provenance"]["group_basis"], "ir_group_id", "group_basis")
    if bases.keys() != groups.keys():
        raise PolicyEvidenceError("UNRESOLVED_GROUP", "必须完整记录 JD IR 组合的处理方式")
    mapped = defaultdict(set)
    for row in draft["build_provenance"]["criterion_basis"]:
        for rid in row["requirement_ids"]:
            mapped[rid].add(row["criterion_id"])
    excluded = {rid for row in data["exclusions"] for rid in row["requirement_ids"]}
    mapped_group_ids = set()

    def members(gid, parents):
        if gid in parents:
            raise PolicyEvidenceError("UNRESOLVED_GROUP", "JD IR 组合存在循环")
        leaves = set()
        for member in _require_str_list(groups[gid]["member_ids"], "JD IR members", non_empty=True):
            if member in groups:
                leaves.update(members(member, parents | {gid}))
            elif member in data["ir_units"]:
                leaves.add(member)
            else:
                raise PolicyEvidenceError("UNRESOLVED_GROUP", "JD IR 组合成员不存在")
        return leaves

    for gid, row in bases.items():
        row = _object(row, ("ir_group_id", "criterion_ids", "group_id", "disposition"), "group_basis row")
        leaves = members(gid, set())
        cids = set().union(*(mapped[rid] for rid in leaves))
        claimed = _require_str_list(row["criterion_ids"], "group_basis.criterion_ids")
        if len(claimed) != len(set(claimed)) or set(claimed) != cids:
            raise PolicyEvidenceError("UNRESOLVED_GROUP", "JD IR 组合与冻结判据的映射不一致")
        disposition = row["disposition"]
        if disposition == "excluded" and not cids and leaves <= excluded and row["group_id"] is None:
            continue
        if not all(mapped[rid] for rid in leaves):
            raise PolicyEvidenceError("UNRESOLVED_GROUP", "组合中存在未明确处理的备选或并列条件")
        if disposition == "in_definition" and len(cids) == 1 and row["group_id"] is None:
            continue
        group_id = row["group_id"]
        if disposition == "group" and isinstance(group_id, str):
            group = data["groups"].get(group_id)
            if (group and group["operator"] == groups[gid]["operator"] and set(group["criterion_ids"]) == cids
                    and all(member not in groups for member in groups[gid]["member_ids"])):
                mapped_group_ids.add(group_id)
                continue
        raise PolicyEvidenceError("UNRESOLVED_GROUP", "组合须保留 IR 的全部成员和 AND/OR 原义")
    if mapped_group_ids != data["groups"].keys():
        raise PolicyEvidenceError("UNRESOLVED_GROUP", "待冻结组合缺少可核对的 JD IR 逻辑依据")


def assemble_v2_snapshot(draft, jd_ir, validation, review, *, review_kind, expected_base_version=None) -> dict:
    data = validate_review_bundle(draft, jd_ir, validation)
    review = _check_review(draft, validation, review, review_kind, data)
    base = draft["base_version"]
    if expected_base_version is not None:
        if type(expected_base_version) is not int or expected_base_version < 1:
            raise PolicyEvidenceError("SCHEMA_INVALID", "expected_base_version 必须为 null 或正整数")
        if expected_base_version != base:
            raise PolicyEvidenceError("VERSION_CONFLICT", "请求基准版本与草稿绑定版本不一致")
    _check_group_coverage(draft, data)
    version = (base or 0) + 1
    reviewer, reviewed_at = review["reviewed_by"], review["reviewed_at"]
    provenance = {key: draft["build_provenance"][key] for key in _PROVENANCE_KEYS + _PROVENANCE_V2_FIELDS}
    ir_issues = {row["issue_id"] for row in jd_ir["issues"]}
    provenance["ir_issue_resolutions"] = [
        {"issue_id": row["issue_id"], "reason": row["reason"]} for row in review["issue_resolutions"]
        if row["issue_id"] in ir_issues and row["action"] == "resolve"
    ]
    description = draft["proposed_description"]
    snapshot = {
        "schema_version": POLICY_V2_SCHEMA_VERSION,
        **{key: draft[key] for key in ("policy_id", "role_id", "role_name", "profile_id", "department",
                                     "sources", "evidence_guidelines_ref")},
        "version": version, "state": "frozen", "description": description["text"] if description else None,
        "business_challenge": [row["text"] for row in draft["proposed_business_challenge"]],
        "criteria": [{**row, "review_status": "approved"} for row in draft["proposed_criteria"]],
        "groups": draft["proposed_groups"], "hard_filter_ids": draft["proposed_hard_filter_ids"],
        "red_line_ids": draft["proposed_red_line_ids"],
        "exclusions": [
            {"source_ref": ref, "reason": row["reason"], "reviewed_by": reviewer, "reviewed_at": reviewed_at}
            for row in data["exclusions"] for ref in row["source_refs"]
        ],
        "build_provenance": provenance,
        "approval": {
            "approval_id": generate_opaque_id("APR", [draft["draft_sha256"], version, sha256_json(review)]),
            "reviewed_by": reviewer, "reviewed_at": reviewed_at, "review_kind": review_kind,
            "draft_sha256": draft["draft_sha256"],
        },
    }
    snapshot["snapshot_sha256"] = compute_snapshot_hash(snapshot)
    return validate_policy_v2_snapshot(snapshot, jd_ir=jd_ir)


def _renumber_revision(original, draft) -> None:
    before = _indexed(original["proposed_criteria"], "criterion_id", "original criteria")
    old_groups = _indexed(original["proposed_groups"], "group_id", "original groups")
    cid_map = {cid: cid if cid in before else generate_opaque_id("CRT", [original["draft_id"], row])
               for cid, row in _indexed(draft["proposed_criteria"], "criterion_id", "proposed criteria").items()}
    gid_map = {gid: gid if gid in old_groups else generate_opaque_id("GRP", [original["draft_id"], row])
               for gid, row in _indexed(draft["proposed_groups"], "group_id", "proposed groups").items()}
    for row in draft["proposed_criteria"]:
        row["criterion_id"] = cid_map[row["criterion_id"]]
        row["group_id"] = gid_map.get(row["group_id"], row["group_id"])
    for row in draft["proposed_groups"]:
        row["group_id"] = gid_map[row["group_id"]]
        row["criterion_ids"] = [cid_map.get(cid, cid) for cid in row["criterion_ids"]]
    for field in ("proposed_hard_filter_ids", "proposed_red_line_ids"):
        draft[field] = [cid_map.get(cid, cid) for cid in draft[field]]
    for row in draft["build_provenance"]["criterion_basis"]:
        row["criterion_id"] = cid_map.get(row["criterion_id"], row["criterion_id"])
    for row in draft["build_provenance"]["group_basis"]:
        row["criterion_ids"] = [cid_map.get(cid, cid) for cid in row["criterion_ids"]]
        row["group_id"] = gid_map.get(row["group_id"], row["group_id"])


def revise_v2_draft(draft, jd_ir, validation, revision) -> tuple[dict, dict]:
    validate_review_bundle(draft, jd_ir, validation)
    revision = _require_mapping(revision, "revision")
    if revision.get("schema_version") == REVIEW_SCHEMA:
        if any(revision.get(key) != value for key, value in _binding(draft, validation).items()):
            raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "修改用 ReviewDecision 没有绑定当前草稿、IR 和校验")
        revision = {**{key: revision.get(key) for key in ("draft_sha256", "reviewed_by", "reviewed_at", "changes")},
                    "reason": revision.get("revision_reason")}
    patch = _object(revision, ("draft_sha256", "reviewed_by", "reviewed_at", "reason", "changes"), "revision")
    if patch["draft_sha256"] != draft["draft_sha256"]:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "修订记录没有绑定当前草稿")
    _human(patch["reviewed_by"], "revision.reviewed_by")
    _human(patch["reason"], "revision.reason")
    _timestamp(patch["reviewed_at"], "revision.reviewed_at")
    changes = _require_mapping(patch["changes"], "revision.changes")
    if not changes or changes.keys() - set(_EDITABLE):
        raise PolicyEvidenceError("SCHEMA_INVALID", "只能修订草稿的判据、组合、索引、背景或排除提案")
    updated = deepcopy(draft)
    provenance = updated["build_provenance"]
    for key, val in changes.items():
        (provenance if key in ("criterion_basis", "group_basis") else updated)[key] = deepcopy(val)
    try:
        _renumber_revision(draft, updated)
        provenance["background_refs"] = _background(updated)
    except (KeyError, AttributeError, TypeError) as exc:
        raise PolicyEvidenceError("SCHEMA_INVALID", "人工修订包含缺失或无效的结构字段") from exc
    provenance.setdefault("revision_history", []).append({
        **{key: patch[key] for key in ("draft_sha256", "reviewed_by", "reviewed_at", "reason")},
        "draft_id": draft["draft_id"],
    })
    updated["draft_id"] = generate_opaque_id("DRF", [draft["draft_id"], revision])
    updated["draft_sha256"] = compute_draft_hash(updated)
    receipt = {**validation, "draft_sha256": updated["draft_sha256"], "criteria_count": len(updated["proposed_criteria"]),
               "revision_of": draft["draft_sha256"]}
    validate_review_bundle(updated, jd_ir, receipt)
    return updated, receipt
