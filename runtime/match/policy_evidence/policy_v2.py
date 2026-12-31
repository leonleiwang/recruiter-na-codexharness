"""Policy 2.0 frozen contract and deterministic business defaults."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from math import isfinite
from typing import Any

from .contracts import (
    DIMENSIONS, LEVELS, POLICY_V2_SCHEMA_VERSION, PolicyEvidenceError,
    _APPROVAL_KEYS, _EXCLUSION_KEYS, _FULL_POLICY_SNAPSHOT_KEYS, _PROVENANCE_KEYS,
    _is_placeholder_text, _require_enum, _require_keys, _require_mapping, _require_non_empty_str,
    _require_optional_non_empty_str, _require_rfc3339, _require_sha256, _require_str_list,
    _validate_policy_index, compute_snapshot_hash, sha256_json, validate_build_provenance,
    validate_criterion_group, validate_opaque_id, validate_source_document, validate_source_ref,
)
from .jd_ir import JD_IR_SCHEMA_VERSION

POLICY_V2_DEFAULT_RULES_VERSION = "policy-defaults/2.0"
VERIFICATION_METHODS = ("resume", "interview", "document")
REVIEW_KINDS = ("developer_experiment", "business_approval")
_REQUIREMENT_KINDS = ("education", "major", "certificate", "work_experience", "other", "prohibition")
_DEFAULT_HARD_KINDS = ("education", "major", "certificate")
_CRITERION_KEYS = (
    "criterion_id", "name", "definition", "dimension", "level", "verification_methods",
    "evidence_standard", "source_refs", "group_id", "external_capability_id", "review_status", "revision_note",
)
_PROVENANCE_V2_FIELDS = (
    "jd_ir_ref", "extraction", "construction", "default_rules_version", "criterion_basis", "background_refs",
    "ir_issue_resolutions",
)
_STAGE_KEYS = (
    "provider", "model_id", "model_version", "prompt_version", "prompt_sha256", "config_sha256",
    "response_sha256", "temperature", "thinking_mode",
)
_PLACEHOLDER = frozenset({"无", "待补充", "待定", "暂无", "none", "null", "n/a", "na", "tbd", "todo"})


def _array(value: Any, label: str, *, non_empty: bool = False) -> list:
    if not isinstance(value, list) or (non_empty and not value):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 必须是{'非空' if non_empty else ''}数组")
    return value


def _object(value: Any, keys: tuple, label: str) -> Any:
    obj = _require_mapping(value, label)
    _require_keys(obj, keys, label)
    return obj


def _boolean(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 必须是布尔值")
    return value


def _substantive(value: Any, label: str) -> str:
    text = _require_non_empty_str(value, label)
    if not any(char.isalnum() for char in text) or text.strip(" .。!！?？").casefold() in _PLACEHOLDER:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 需要有实质内容")
    return text


def resolve_policy_v2_rule(
    *,
    requirement_kind: str,
    explicit_level: str | None,
    explicit_hard: bool,
    allows_exception: bool,
) -> dict:
    """Apply §7.1 to already interpreted source semantics, never to keywords."""
    _require_enum(requirement_kind, _REQUIREMENT_KINDS, "requirement_kind")
    if explicit_level is not None:
        _require_enum(explicit_level, LEVELS, "explicit_level")
    _boolean(explicit_hard, "explicit_hard")
    _boolean(allows_exception, "allows_exception")
    if explicit_hard and (explicit_level == "preferred" or allows_exception or requirement_kind == "prohibition"):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "重要程度、例外或禁止方向与硬性标记冲突，需人工确认")
    if requirement_kind == "prohibition":
        return {"level": explicit_level or "must", "hard_filter": False, "red_line": True, "basis": "prohibition"}
    if explicit_level == "preferred" or allows_exception:
        return {"level": explicit_level or "preferred", "hard_filter": False, "red_line": False,
                "basis": "explicit_preference" if explicit_level == "preferred" else "explicit_exception"}
    if explicit_hard:
        return {"level": "must", "hard_filter": True, "red_line": False, "basis": "explicit_hard"}
    if requirement_kind in _DEFAULT_HARD_KINDS:
        return {"level": "must", "hard_filter": True, "red_line": False,
                "basis": "explicit_level" if explicit_level else "default_gate"}
    if requirement_kind == "work_experience":
        return {"level": "must", "hard_filter": False, "red_line": False,
                "basis": "explicit_level" if explicit_level else "default_must"}
    return {"level": explicit_level or "preferred", "hard_filter": False, "red_line": False,
            "basis": "explicit_level" if explicit_level else "default_preference"}


def validate_policy_v2_evidence_standard(value: Any, label: str = "EvidenceStandard") -> None:
    obj = _object(value, ("required_facts", "partial_rule", "contradiction_rule"), label)
    for index, fact in enumerate(_array(obj["required_facts"], f"{label}.required_facts", non_empty=True)):
        _substantive(fact, f"{label}.required_facts[{index}]")
    for field in ("partial_rule", "contradiction_rule"):
        _substantive(obj[field], f"{label}.{field}")


def _refs(value: Any, sources: dict, label: str, *, non_empty: bool = True) -> list:
    return [validate_source_ref(ref, sources, f"{label}[{index}]")
            for index, ref in enumerate(_array(value, label, non_empty=non_empty))]


def _criterion(item: Any, sources: dict, label: str, *, frozen: bool = True) -> Any:
    row = _object(item, _CRITERION_KEYS, label)
    validate_opaque_id(row["criterion_id"], f"{label}.criterion_id")
    for field in ("name", "definition"):
        _substantive(row[field], f"{label}.{field}")
    dimension = _require_enum(row["dimension"], (*DIMENSIONS, "trait"), f"{label}.dimension")
    if frozen or row["level"] is not None:
        _require_enum(row["level"], LEVELS, f"{label}.level")
    methods = _require_str_list(row["verification_methods"], f"{label}.verification_methods", non_empty=frozen)
    for method in methods:
        _require_enum(method, VERIFICATION_METHODS, f"{label}.verification_methods")
    if len(set(methods)) != len(methods) or (dimension == "trait" and methods and methods != ["interview"]):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 核验渠道重复，或 trait 使用了面试之外的渠道")
    if frozen or row["evidence_standard"] is not None:
        validate_policy_v2_evidence_standard(row["evidence_standard"], f"{label}.evidence_standard")
    _refs(row["source_refs"], sources, f"{label}.source_refs")
    for field in ("group_id", "external_capability_id"):
        if row[field] is not None:
            validate_opaque_id(row[field], f"{label}.{field}")
    status = "approved" if frozen else "pending"
    if row["review_status"] != status:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label}.review_status 必须为 {status}")
    _require_optional_non_empty_str(row["revision_note"], f"{label}.revision_note")
    return row


def _stage(value: Any, label: str, *, extraction: bool = False) -> None:
    keys = _STAGE_KEYS + (("repair",) if extraction else ())
    stage = _object(value, keys, label)
    for field in ("provider", "model_id", "prompt_version"):
        _require_non_empty_str(stage[field], f"{label}.{field}")
    for field in ("model_version", "thinking_mode"):
        _require_optional_non_empty_str(stage[field], f"{label}.{field}")
    for field in ("prompt_sha256", "config_sha256", "response_sha256"):
        _require_sha256(stage[field], f"{label}.{field}")
    temperature = stage["temperature"]
    if temperature is not None and (type(temperature) not in (int, float) or not 0 <= temperature <= 2
                                    or not isfinite(temperature)):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label}.temperature 必须为 null 或 [0, 2] 有限数值")
    if extraction and stage["repair"] is not None:
        repair = _object(stage["repair"], ("prompt_version", "prompt_sha256", "config_sha256", "response_sha256"),
                         f"{label}.repair")
        _require_non_empty_str(repair["prompt_version"], f"{label}.repair.prompt_version")
        for field in ("prompt_sha256", "config_sha256", "response_sha256"):
            _require_sha256(repair[field], f"{label}.repair.{field}")


def _validate_provenance(obj: Any, sources: dict, snapshot: Any) -> Any:
    provenance = _object(obj, _PROVENANCE_KEYS + _PROVENANCE_V2_FIELDS, "build_provenance")
    validate_build_provenance({key: provenance[key] for key in _PROVENANCE_KEYS})
    ir_ref = _object(provenance["jd_ir_ref"], ("ir_id", "ir_sha256"), "build_provenance.jd_ir_ref")
    validate_opaque_id(ir_ref["ir_id"], "build_provenance.jd_ir_ref.ir_id")
    _require_sha256(ir_ref["ir_sha256"], "build_provenance.jd_ir_ref.ir_sha256")
    _stage(provenance["extraction"], "build_provenance.extraction", extraction=True)
    _stage(provenance["construction"], "build_provenance.construction")
    for field in ("provider", "model_id", "model_version", "prompt_version"):
        if provenance[field] != provenance["construction"][field]:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"build_provenance.{field} 与构建阶段不一致")
    _require_enum(provenance["default_rules_version"], (POLICY_V2_DEFAULT_RULES_VERSION,), "default_rules_version")
    manifest = [{key: source[key] for key in ("source_id", "kind", "content_sha256", "source_path")}
                for source in sources.values() if source["kind"] in ("jd", "profile")]
    if not manifest or provenance["source_bundle_sha256"] != sha256_json(manifest):
        raise PolicyEvidenceError("SOURCE_INVALID", "Policy 2.0 来源包指纹与 JD/画像不一致")

    background = _object(provenance["background_refs"], ("description", "business_challenge"), "background_refs")
    description_refs = _refs(background["description"], sources, "background_refs.description", non_empty=False)
    challenges = _array(background["business_challenge"], "background_refs.business_challenge")
    if bool(description_refs) != (snapshot["description"] is not None) or len(challenges) != len(snapshot["business_challenge"]):
        raise PolicyEvidenceError("SOURCE_INVALID", "岗位背景与原文证据不一一对应")
    for index, refs in enumerate(challenges):
        _refs(refs, sources, f"background_refs.business_challenge[{index}]")
    resolved = set()
    for index, item in enumerate(_array(provenance["ir_issue_resolutions"], "ir_issue_resolutions")):
        label = f"ir_issue_resolutions[{index}]"
        resolution = _object(item, ("issue_id", "reason"), label)
        issue_id = validate_opaque_id(resolution["issue_id"], f"{label}.issue_id")
        _substantive(resolution["reason"], f"{label}.reason")
        if issue_id in resolved:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 包含重复问题 ID")
        resolved.add(issue_id)
    return provenance


def _validate_bases(provenance: Any, criteria: dict, sources: dict, hard: set, red: set) -> None:
    raw = _array(provenance["criterion_basis"], "build_provenance.criterion_basis", non_empty=True)
    seen = set()
    for index, item in enumerate(raw):
        label = f"build_provenance.criterion_basis[{index}]"
        basis = _object(item, ("criterion_id", "requirement_ids", "requirement_kind", "explicit_level", "explicit_hard",
                              "allows_exception", "basis", "prohibition_ref", "prohibited_fact"), label)
        cid = validate_opaque_id(basis["criterion_id"], f"{label}.criterion_id")
        if cid in seen or cid not in criteria:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 包含重复或未知判据 ID")
        seen.add(cid)
        criterion = criteria[cid]
        requirements = _require_str_list(basis["requirement_ids"], f"{label}.requirement_ids")
        for requirement in requirements:
            validate_opaque_id(requirement, f"{label}.requirement_ids")
        if len(requirements) != len(set(requirements)):
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label}.requirement_ids 重复")
        if not requirements and not any(sources[ref["source_id"]]["kind"] == "human_amendment"
                                        for ref in criterion["source_refs"]):
            raise PolicyEvidenceError("SOURCE_INVALID", f"{cid} 缺少 JD IR 或人工补录的原文依据")
        rule = resolve_policy_v2_rule(**{key: basis[key] for key in
                                      ("requirement_kind", "explicit_level", "explicit_hard", "allows_exception")})
        actual = (criterion["level"], cid in hard, cid in red, basis["basis"])
        expected = (rule["level"], rule["hard_filter"], rule["red_line"], rule["basis"])
        legacy_work_exp_ok = (
            basis["requirement_kind"] == "work_experience"
            and not basis["explicit_hard"]
            and not basis["allows_exception"]
            and basis["explicit_level"] in (None, "must")
            and actual == ("must", True, False, "explicit_level" if basis["explicit_level"] else "default_gate")
        )
        if actual != expected and not legacy_work_exp_ok:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{cid} 的重要程度或索引与原文规则依据不一致")
        if rule["red_line"]:
            ref = validate_source_ref(basis["prohibition_ref"], sources, f"{label}.prohibition_ref")
            fact = _substantive(basis["prohibited_fact"], f"{label}.prohibited_fact")
            if (ref not in criterion["source_refs"] or sources[ref["source_id"]]["kind"] not in ("jd", "profile")
                    or not requirements):
                raise PolicyEvidenceError("SOURCE_INVALID", f"{cid} 红线必须追溯到 JD 或画像的禁止条款")
            if criterion["definition"] != fact:
                raise PolicyEvidenceError("SCHEMA_INVALID", f"{cid} 红线 definition 必须表达已记录的禁止事实")
        elif basis["prohibition_ref"] is not None or basis["prohibited_fact"] is not None:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{cid} 普通要求不能标记禁止事实")
    if seen != criteria.keys():
        raise PolicyEvidenceError("SCHEMA_INVALID", "存在缺少规则来源的判据")


def _verified_ir_header(provenance: Any, jd_ir: Any) -> Any:
    ir = _require_mapping(jd_ir, "JD IR")
    ref = provenance["jd_ir_ref"]
    if (ir.get("schema_version") != JD_IR_SCHEMA_VERSION or ir.get("ir_id") != ref["ir_id"]
            or ir.get("ir_sha256") != ref["ir_sha256"]
            or sha256_json({key: val for key, val in ir.items() if key != "ir_sha256"}) != ref["ir_sha256"]):
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "Policy 2.0 与 JD IR 版本或指纹不一致")
    ir_provenance = _require_mapping(ir.get("build_provenance"), "JD IR.build_provenance")
    if ir_provenance.get("source_bundle_sha256") != provenance["source_bundle_sha256"]:
        raise PolicyEvidenceError("SOURCE_INVALID", "Policy 2.0 与 JD IR 的来源包不同")
    stage_fields = ("prompt_version", "prompt_sha256", "config_sha256", "response_sha256")
    stages = [_require_mapping(stage, "JD IR stage") for stage in
              _array(ir_provenance.get("stages", [ir_provenance]), "JD IR stages", non_empty=True)]
    extraction = provenance["extraction"]
    if any(extraction[key] != ir_provenance.get(key) for key in ("provider", "model_id", "model_version")) or any(
        extraction[key] != stages[0].get(key) for key in stage_fields
    ):
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "Policy 2.0 与 JD IR 提取记录不一致")
    expected_repair = {key: stages[1].get(key) for key in stage_fields} if len(stages) == 2 else None
    if len(stages) > 2 or extraction["repair"] != expected_repair:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "Policy 2.0 与 JD IR 修复记录不一致")
    return ir


def _linked_ir(snapshot: Any, jd_ir: Any, sources: dict) -> None:
    """Verify the independent IR artifact when a caller supplies it."""
    provenance = snapshot["build_provenance"]
    ir = _verified_ir_header(provenance, jd_ir)
    resolutions = {row["issue_id"] for row in provenance["ir_issue_resolutions"]}
    issues = {}
    for item in _array(ir.get("issues"), "JD IR.issues"):
        row = _require_mapping(item, "JD IR.issue")
        issue_id = validate_opaque_id(row.get("issue_id"), "JD IR.issue_id")
        if issue_id in issues:
            raise PolicyEvidenceError("SCHEMA_INVALID", "JD IR 包含重复 issue_id")
        issues[issue_id] = row
    if resolutions - issues.keys():
        raise PolicyEvidenceError("SCHEMA_INVALID", "复核解决记录包含未知 JD IR 问题 ID")
    if any(row.get("kind") == "unmapped_source_clause" for row in issues.values()):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "原文条款缺少语义去向，需重建 JD IR 后再冻结")
    if any(row.get("severity") == "blocking" and issue_id not in resolutions for issue_id, row in issues.items()):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "尚有未处理的阻塞 JD IR 问题")
    requirements = {}
    for item in _array(ir.get("requirements"), "JD IR.requirements"):
        row = _require_mapping(item, "JD IR.requirements item")
        rid = validate_opaque_id(row.get("requirement_id"), "JD IR.requirement_id")
        if rid in requirements:
            raise PolicyEvidenceError("SCHEMA_INVALID", "JD IR 包含重复 requirement_id")
        _refs(row.get("source_refs"), sources, "JD IR.requirement.source_refs")
        requirements[rid] = row
    by_id = {row["criterion_id"]: row for row in snapshot["criteria"]}
    mapped = defaultdict(set)
    for basis in provenance["criterion_basis"]:
        ids = basis["requirement_ids"]
        if not all(rid in requirements for rid in ids):
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{basis['criterion_id']} 引用了不存在的 JD IR 单元")
        for rid in ids:
            mapped[rid].add(basis["criterion_id"])
            unit = requirements[rid]
            clause_type = unit.get("clause_type")
            if clause_type == "preference":
                if basis["explicit_level"] != "preferred":
                    raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{basis['criterion_id']} 改变了 JD IR 中的明确重要程度")
            elif clause_type in ("responsibility", "duty"):
                if basis["explicit_level"] not in ("preferred", "must", unit.get("explicit_level")):
                    raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{basis['criterion_id']} 改变了 JD IR 中的明确重要程度")
            else:
                explicit_level = unit.get("explicit_level")
                if explicit_level is not None and explicit_level != basis["explicit_level"]:
                    raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{basis['criterion_id']} 改变了 JD IR 中的明确重要程度")
            prohibited = unit.get("clause_type") == "prohibition" and unit.get("polarity") == "negative"
            if (basis["requirement_kind"] == "prohibition") != prohibited:
                raise PolicyEvidenceError("SOURCE_INVALID", f"{basis['criterion_id']} 的禁止事实与 JD IR 方向不一致")
            row = by_id[basis["criterion_id"]]
            if not any(_contains_ref(ref, original) or _contains_ref(original, ref)
                       for ref in row["source_refs"] for original in unit["source_refs"]):
                raise PolicyEvidenceError("SOURCE_INVALID", f"{basis['criterion_id']} 的原文引用与映射单元无关")
        if basis["requirement_kind"] == "prohibition" and not any(
            _contains_ref(basis["prohibition_ref"], ref)
            for rid in ids for ref in requirements[rid]["source_refs"]
        ):
            raise PolicyEvidenceError("SOURCE_INVALID", f"{basis['criterion_id']} 的禁止依据与 JD IR 不一致")
    background = provenance["background_refs"]
    background_refs = background["description"] + [ref for refs in background["business_challenge"] for ref in refs]
    exclusions = [row["source_ref"] for row in snapshot["exclusions"]]
    for rid in requirements.keys() - mapped.keys():
        row = requirements[rid]
        eligible_refs = exclusions + (background_refs if row.get("clause_type") == "background" else [])
        if not all(any(_contains_ref(ref, original) for ref in eligible_refs) for original in row["source_refs"]):
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"JD IR 单元 {rid} 缺少明确处理去向")
    policy_groups = {(frozenset(group["criterion_ids"]), group["operator"]) for group in snapshot["groups"]}
    for item in _array(ir.get("logic_groups"), "JD IR.logic_groups"):
        group = _require_mapping(item, "JD IR.logic_group")
        members = _require_str_list(group.get("member_ids"), "JD IR.logic_group.member_ids", non_empty=True)
        if all(member in mapped for member in members):
            cids = frozenset(cid for member in members for cid in mapped[member])
            operator = _require_enum(group.get("operator"), ("and", "or"), "JD IR.logic_group.operator")
            if len(cids) > 1 and (cids, operator) not in policy_groups:
                raise PolicyEvidenceError("UNRESOLVED_GROUP", "Policy 2.0 组合未保留 JD IR 的成员或 AND/OR 原义")


def _contains_ref(outer: Any, inner: Any) -> bool:
    return (outer["source_id"] == inner["source_id"] and outer["start"] <= inner["start"]
            and outer["end"] >= inner["end"])


def validate_policy_v2_snapshot(snapshot: Any, *, verify_hash: bool = True, jd_ir: Any = None) -> dict:
    """Check frozen 2.0 data. Supply the separate IR for cross-artifact verification."""
    obj = _object(snapshot, _FULL_POLICY_SNAPSHOT_KEYS + ("evidence_guidelines_ref",), "Policy 2.0")
    _require_enum(obj["schema_version"], (POLICY_V2_SCHEMA_VERSION,), "schema_version")
    if obj["state"] != "frozen":
        raise PolicyEvidenceError("POLICY_NOT_FROZEN", "Policy 2.0 快照状态必须为 frozen")
    for key in ("policy_id", "role_id"):
        validate_opaque_id(obj[key], key)
    if type(obj["version"]) is not int or obj["version"] < 1:
        raise PolicyEvidenceError("SCHEMA_INVALID", "Policy 2.0 version 必须为 >= 1 的整数")
    _require_non_empty_str(obj["role_name"], "role_name")
    for key in ("profile_id", "department", "description"):
        _require_optional_non_empty_str(obj[key], key)
    _require_str_list(obj["business_challenge"], "business_challenge")
    guidelines = _object(obj["evidence_guidelines_ref"], ("version", "sha256"), "evidence_guidelines_ref")
    _require_non_empty_str(guidelines["version"], "evidence_guidelines_ref.version")
    _require_sha256(guidelines["sha256"], "evidence_guidelines_ref.sha256")

    sources = {}
    for index, item in enumerate(_array(obj["sources"], "sources", non_empty=True)):
        source = validate_source_document(item, f"sources[{index}]")
        if source["source_id"] in sources:
            raise PolicyEvidenceError("SOURCE_INVALID", "Policy 2.0 包含重复 source_id")
        sources[source["source_id"]] = source
    criteria = {}
    for index, item in enumerate(_array(obj["criteria"], "criteria", non_empty=True)):
        row = _criterion(item, sources, f"criteria[{index}]")
        cid = row["criterion_id"]
        if cid in criteria:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", f"重复判据 ID: {cid}")
        criteria[cid] = row
    ids = set(criteria)
    hard = set(_validate_policy_index(obj["hard_filter_ids"], "hard_filter_ids", ids))
    red = set(_validate_policy_index(obj["red_line_ids"], "red_line_ids", ids))
    if hard & red:
        raise PolicyEvidenceError("SCHEMA_INVALID", "同一判据不能同时属于硬条件和禁止事实")
    groups = set()
    membership = {}
    for index, item in enumerate(_array(obj["groups"], "groups")):
        group = validate_criterion_group(item, sources, ids, frozen=True, label=f"groups[{index}]")
        gid, members = group["group_id"], group["criterion_ids"]
        if gid in groups or any(cid in membership for cid in members):
            raise PolicyEvidenceError("SCHEMA_INVALID", "组合 ID 重复或同一判据属于多个组合")
        if red.intersection(members) and not red.issuperset(members):
            raise PolicyEvidenceError("UNRESOLVED_GROUP", "禁止事实和正向要求不得混用同一组合")
        groups.add(gid)
        membership.update(dict.fromkeys(members, gid))
    for cid, row in criteria.items():
        if row["group_id"] != membership.get(cid):
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{cid} 的 group_id 与组成员引用不一致")

    for index, item in enumerate(_array(obj["exclusions"], "exclusions")):
        label = f"exclusions[{index}]"
        exclusion = _object(item, _EXCLUSION_KEYS, label)
        validate_source_ref(exclusion["source_ref"], sources, f"{label}.source_ref")
        _substantive(exclusion["reason"], f"{label}.reason")
        _require_non_empty_str(exclusion["reviewed_by"], f"{label}.reviewed_by")
        _require_rfc3339(exclusion["reviewed_at"], f"{label}.reviewed_at")
    approval = _object(obj["approval"], _APPROVAL_KEYS + ("review_kind",), "approval")
    validate_opaque_id(approval["approval_id"], "approval.approval_id")
    reviewer = _require_non_empty_str(approval["reviewed_by"], "approval.reviewed_by")
    if _is_placeholder_text(reviewer):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "approval.reviewed_by 必须是实际复核身份")
    _require_rfc3339(approval["reviewed_at"], "approval.reviewed_at")
    _require_sha256(approval["draft_sha256"], "approval.draft_sha256")
    _require_enum(approval["review_kind"], REVIEW_KINDS, "approval.review_kind")
    provenance = _validate_provenance(obj["build_provenance"], sources, obj)
    _validate_bases(provenance, criteria, sources, hard, red)
    if jd_ir is not None:
        _linked_ir(obj, jd_ir, sources)
    digest = _require_sha256(obj["snapshot_sha256"], "snapshot_sha256")
    if verify_hash and compute_snapshot_hash(obj) != digest:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "Policy 2.0 快照指纹校验失败")
    return deepcopy(dict(obj))
