"""Policy Evidence MVP 核心数据契约、哈希规范与强校验器（§4 / §5 / §7 / §11）。

本模块为完全独立的新契约体系，不依赖旧版 registry、V1 词典或旧 V2 schema。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any
import uuid

# ---------------------------------------------------------------------------
# Schema 版本常量
# ---------------------------------------------------------------------------
POLICY_SCHEMA_VERSION = "match-policy/1.0"
FULL_POLICY_SCHEMA_VERSION = "match-policy/1.1"
POLICY_V2_SCHEMA_VERSION = "match-policy/2.0"
POLICY_DRAFT_SCHEMA_VERSION = "match-policy-draft/1.0"
FULL_POLICY_DRAFT_SCHEMA_VERSION = "match-policy-draft/1.1"
POLICY_REVIEW_SCHEMA_VERSION = "match-policy-review/1.0"
FULL_POLICY_REVIEW_SCHEMA_VERSION = "match-policy-review/1.1"
REVIEW_REQUEST_SCHEMA_VERSION = "match-policy-review-request/1.0"
REVIEW_REPORT_SCHEMA_VERSION = "match-policy-evidence/1.2"
BATCH_REPORT_SCHEMA_VERSION = "match-policy-evidence-batch/1.0"

# ---------------------------------------------------------------------------
# 固定枚举（大小写敏感）
# ---------------------------------------------------------------------------
LEVELS = ("must", "preferred")
DRAFT_LEVELS = ("must", "preferred", "unknown")

DECISION_MODES = ("hard_gate", "resume_evidence", "interview_verify", "preference")
DRAFT_DECISION_MODES = ("hard_gate", "resume_evidence", "interview_verify", "preference", "unresolved")

DIMENSIONS = ("capability", "experience", "qualification", "other")
SOURCE_KINDS = ("jd", "profile", "human_amendment")
GROUP_OPERATORS = ("and", "or")
DRAFT_GROUP_OPERATORS = ("and", "or", "unresolved")

EVIDENCE_RELATIONS = ("direct", "partial", "related", "contradictory", "irrelevant", "uncertain")
EVIDENCE_KINDS = ("work_claim", "project_claim", "knowledge_claim", "learning", "intent", "other")
SUBJECTS = ("candidate", "team", "other", "unknown")
POLARITIES = ("affirmed", "negated", "qualified", "unknown")

CRITERION_RESULTS = ("satisfied", "not_satisfied", "unknown", "conflicting")
EVIDENCE_STATUSES = ("confirmed", "partial", "none")
PROCESSING_STATUSES = ("processed", "partial", "failed", "unprocessed", "not_applicable")
GROUNDING_STATUSES = ("verified", "rejected", "ambiguous")
REPORT_STATUSES = ("complete", "partial", "failed", "invalid_input")
REVIEW_MODES = ("binary", "ternary")

POLICY_STATES = ("draft", "pending_review", "frozen")
CRITERION_REVIEW_STATUSES = ("pending", "approved", "revised", "excluded")
REVIEW_ACTIONS = ("approve", "revise", "exclude")
ISSUE_ACTIONS = ("resolve", "exclude")

# ---------------------------------------------------------------------------
# 机器可识别错误码（§11）
# ---------------------------------------------------------------------------
ERROR_CODES = frozenset({
    "POLICY_NOT_FROZEN",
    "POLICY_HASH_MISMATCH",
    "VERSION_CONFLICT",
    "SOURCE_INVALID",
    "REVIEW_INCOMPLETE",
    "UNRESOLVED_GROUP",
    "AUTH_REQUIRED",
    "DOCUMENT_EMPTY",
    "INPUT_BUDGET_EXCEEDED",
    "MODEL_TIMEOUT",
    "MODEL_UNAVAILABLE",
    "MODEL_INVALID_OUTPUT",
    "MISSING_CRITERION",
    "DUPLICATE_CRITERION",
    "UNKNOWN_CRITERION",
    "QUOTE_INVALID",
    "QUOTE_AMBIGUOUS",
    "EVIDENCE_CONFLICT",
    "PATH_TRAVERSAL",
    "EXPORT_FAILED",
    "SCHEMA_INVALID",
})

_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class PolicyEvidenceError(ValueError):
    """带机器可读错误码的领域异常。"""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"未知错误码: {code}")
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = dict(details) if details else {}


# ---------------------------------------------------------------------------
# 规范 JSON、严格解析、Hash 与 ID 工具（§4）
# ---------------------------------------------------------------------------
def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"JSON 存在重复键: {key}")
        obj[key] = value
    return obj


def _reject_non_finite(token: str) -> Any:
    raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"JSON 不允许非有限数值: {token}")


def parse_strict_json(raw: str | bytes) -> Any:
    """严格解析 JSON：拒绝重复 key、NaN/Infinity 与非法语法。"""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", "JSON 不是合法 UTF-8") from exc
    if not isinstance(raw, str):
        raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", "待解析内容必须是 JSON 字符串")
    try:
        return json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except PolicyEvidenceError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"JSON 解析失败: {exc}") from exc


def canonical_json(value: Any) -> str:
    """规范 JSON 序列化（§4）：sort_keys=True, ensure_ascii=False, compact, allow_nan=False。"""
    try:
        return json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"对象无法规范序列化为 JSON: {exc}") from exc


def sha256_text(text: str) -> str:
    if not isinstance(text, str):
        raise PolicyEvidenceError("SCHEMA_INVALID", "待哈希文本必须是字符串")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_text(canonical_json(value))


def compute_snapshot_hash(snapshot: Mapping[str, Any]) -> str:
    """计算冻结 Policy 快照 SHA-256（排除 snapshot_sha256 字段本身）。"""
    payload = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    return sha256_json(payload)


def compute_draft_hash(draft: Mapping[str, Any]) -> str:
    """计算 Policy Draft SHA-256（排除 draft_sha256 字段本身）。"""
    payload = {k: v for k, v in draft.items() if k != "draft_sha256"}
    return sha256_json(payload)


def utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_opaque_id(value: Any, field: str, *, code: str = "SCHEMA_INVALID") -> str:
    if not isinstance(value, str) or not _OPAQUE_ID_RE.fullmatch(value) or ".." in value:
        raise PolicyEvidenceError(code, f"非法 ID 字段 {field}: {value!r}")
    return value


def generate_opaque_id(prefix: str, seed: Any | None = None) -> str:
    validate_opaque_id(prefix, "prefix")
    if seed is not None:
        digest = sha256_json(seed)[:12].upper()
        return f"{prefix}-{digest}"
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


# ---------------------------------------------------------------------------
# 基础字段检查辅助函数
# ---------------------------------------------------------------------------
def _require_mapping(value: Any, label: str, *, code: str = "SCHEMA_INVALID") -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PolicyEvidenceError(code, f"{label} 必须是 JSON 对象")
    return value


def _require_keys(
    obj: Mapping[str, Any],
    required: Sequence[str],
    label: str,
    *,
    code: str = "SCHEMA_INVALID",
) -> None:
    req_set = set(required)
    actual = set(obj.keys())
    missing = sorted(req_set - actual)
    extra = sorted(actual - req_set)
    if missing:
        raise PolicyEvidenceError(code, f"{label} 缺少必需字段: {', '.join(missing)}")
    if extra:
        raise PolicyEvidenceError(code, f"{label} 包含未定义字段: {', '.join(extra)}")


def _require_non_empty_str(value: Any, label: str, *, code: str = "SCHEMA_INVALID") -> str:
    if not isinstance(value, str) or not value.strip():
        raise PolicyEvidenceError(code, f"{label} 必须是非空字符串")
    return value


def _require_optional_non_empty_str(value: Any, label: str, *, code: str = "SCHEMA_INVALID") -> str | None:
    if value is None:
        return None
    return _require_non_empty_str(value, label, code=code)


def _require_sha256(value: Any, label: str, *, code: str = "SCHEMA_INVALID") -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise PolicyEvidenceError(code, f"{label} 必须是 64 位小写 hex SHA-256")
    return value


def _require_rfc3339(value: Any, label: str, *, code: str = "SCHEMA_INVALID") -> str:
    if not isinstance(value, str) or not _RFC3339_RE.fullmatch(value):
        raise PolicyEvidenceError(code, f"{label} 必须是 RFC3339 时间字符串")
    return value


def _require_enum(value: Any, allowed: Sequence[str], label: str, *, code: str = "SCHEMA_INVALID") -> str:
    if not isinstance(value, str) or value not in allowed:
        raise PolicyEvidenceError(code, f"{label} 值非法: {value!r}，允许: {', '.join(allowed)}")
    return value


def _require_str_list(
    value: Any, label: str, *, non_empty: bool = False, code: str = "SCHEMA_INVALID",
) -> list[str]:
    if not isinstance(value, list):
        raise PolicyEvidenceError(code, f"{label} 必须是数组")
    if non_empty and not value:
        raise PolicyEvidenceError(code, f"{label} 不能为空数组")
    out: list[str] = []
    for idx, item in enumerate(value):
        out.append(_require_non_empty_str(item, f"{label}[{idx}]", code=code))
    return out


# ---------------------------------------------------------------------------
# Policy 核心对象校验器（§5）
# ---------------------------------------------------------------------------
_SOURCE_DOC_KEYS = ("source_id", "kind", "content", "content_sha256", "source_path")
_SOURCE_REF_KEYS = ("source_id", "source_hash", "start", "end", "quote")
_EVIDENCE_EXAMPLE_KEYS = ("example_id", "text", "relation", "rationale")
_EVIDENCE_STANDARD_KEYS = (
    "required_facts",
    "allowed_evidence_kinds",
    "direct_rule",
    "partial_rule",
    "related_rule",
    "contradiction_rule",
    "examples",
)
_CRITERION_KEYS = (
    "criterion_id",
    "name",
    "dimension",
    "definition",
    "level",
    "decision_mode",
    "action",
    "object",
    "qualifiers",
    "evidence_standard",
    "source_refs",
    "group_id",
    "external_capability_id",
    "review_status",
    "revision_note",
)
_GROUP_KEYS = ("group_id", "operator", "criterion_ids", "source_refs", "rationale")
_EXCLUSION_KEYS = ("source_ref", "reason", "reviewed_by", "reviewed_at")
_APPROVAL_KEYS = ("approval_id", "reviewed_by", "reviewed_at", "draft_sha256")
_PROVENANCE_KEYS = ("provider", "model_id", "model_version", "prompt_version", "source_bundle_sha256")
_POLICY_SNAPSHOT_KEYS = (
    "schema_version",
    "policy_id",
    "version",
    "role_id",
    "role_name",
    "profile_id",
    "department",
    "state",
    "sources",
    "criteria",
    "groups",
    "exclusions",
    "approval",
    "build_provenance",
    "snapshot_sha256",
)
POLICY_BACKGROUND_FIELDS = ("description", "business_challenge")
POLICY_INDEX_NAMES = ("hard_filter", "red_line")
_FULL_POLICY_INDEX_FIELDS = tuple(f"{name}_ids" for name in POLICY_INDEX_NAMES)
_FULL_POLICY_SNAPSHOT_KEYS = _POLICY_SNAPSHOT_KEYS + POLICY_BACKGROUND_FIELDS + _FULL_POLICY_INDEX_FIELDS
_POLICY_DRAFT_KEYS = (
    "schema_version",
    "draft_id",
    "policy_id",
    "base_version",
    "role_id",
    "role_name",
    "profile_id",
    "department",
    "sources",
    "proposed_criteria",
    "proposed_groups",
    "issues",
    "draft_sha256",
    "build_provenance",
    "state",
)
_FULL_POLICY_DRAFT_KEYS = _POLICY_DRAFT_KEYS + (
    "proposed_description", "proposed_business_challenge", "proposed_hard_filter_ids", "proposed_red_line_ids",
)
_POLICY_ISSUE_KEYS = ("issue_id", "kind", "message", "source_refs")
_POLICY_REVIEW_KEYS = (
    "schema_version",
    "draft_id",
    "draft_sha256",
    "reviewed_by",
    "decisions",
    "group_decisions",
    "issue_resolutions",
    "reviewed_at",
)
_FULL_POLICY_REVIEW_KEYS = _POLICY_REVIEW_KEYS + (
    "background_decisions", "hard_filter_review", "red_line_review",
)
_POLICY_REVIEW_ADDITIONS = ("added_criteria", "added_groups")
_CRITERION_DECISION_KEYS = ("criterion_id", "action", "revised_criterion", "reason")
_GROUP_DECISION_KEYS = ("group_id", "action", "revised_group", "reason")
_ISSUE_RESOLUTION_KEYS = ("issue_id", "action", "reason", "source_refs")


def validate_source_document(doc: Any, label: str = "SourceDocument") -> dict[str, Any]:
    obj = _require_mapping(doc, label, code="SOURCE_INVALID")
    _require_keys(obj, _SOURCE_DOC_KEYS, label, code="SOURCE_INVALID")
    source_id = validate_opaque_id(obj["source_id"], f"{label}.source_id", code="SOURCE_INVALID")
    kind = _require_enum(obj["kind"], SOURCE_KINDS, f"{label}.kind", code="SOURCE_INVALID")
    content = _require_non_empty_str(obj["content"], f"{label}.content", code="SOURCE_INVALID")
    content_sha256 = _require_sha256(obj["content_sha256"], f"{label}.content_sha256", code="SOURCE_INVALID")
    if sha256_text(content) != content_sha256:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label} 内容与 content_sha256 不一致")
    source_path = _require_non_empty_str(obj["source_path"], f"{label}.source_path", code="SOURCE_INVALID")
    return {
        "source_id": source_id,
        "kind": kind,
        "content": content,
        "content_sha256": content_sha256,
        "source_path": source_path,
    }


def validate_source_ref(
    ref: Any,
    sources_by_id: Mapping[str, Mapping[str, Any]],
    label: str = "SourceRef",
) -> dict[str, Any]:
    obj = _require_mapping(ref, label, code="SOURCE_INVALID")
    _require_keys(obj, _SOURCE_REF_KEYS, label, code="SOURCE_INVALID")
    source_id = validate_opaque_id(obj["source_id"], f"{label}.source_id", code="SOURCE_INVALID")
    if source_id not in sources_by_id:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label} 引用了未知来源: {source_id}")
    source_doc = sources_by_id[source_id]
    source_hash = _require_sha256(obj["source_hash"], f"{label}.source_hash", code="SOURCE_INVALID")
    if source_hash != source_doc["content_sha256"]:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label}.source_hash 与来源 {source_id} 不一致")
    start = obj["start"]
    end = obj["end"]
    if type(start) is not int or type(end) is not int:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label} start/end 必须是整数")
    content = source_doc["content"]
    if not (0 <= start < end <= len(content)):
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label} 区间 [{start}, {end}) 越界")
    quote = _require_non_empty_str(obj["quote"], f"{label}.quote", code="SOURCE_INVALID")
    if content[start:end] != quote:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label}.quote 与来源原文 [{start}, {end}) 不一致")
    return {
        "source_id": source_id,
        "source_hash": source_hash,
        "start": start,
        "end": end,
        "quote": quote,
    }


def validate_evidence_example(example: Any, label: str = "EvidenceExample") -> dict[str, Any]:
    obj = _require_mapping(example, label)
    _require_keys(obj, _EVIDENCE_EXAMPLE_KEYS, label)
    return {
        "example_id": validate_opaque_id(obj["example_id"], f"{label}.example_id"),
        "text": _require_non_empty_str(obj["text"], f"{label}.text"),
        "relation": _require_enum(obj["relation"], EVIDENCE_RELATIONS, f"{label}.relation"),
        "rationale": _require_non_empty_str(obj["rationale"], f"{label}.rationale"),
    }


def validate_evidence_standard(
    standard: Any,
    *,
    strict: bool,
    label: str = "EvidenceStandard",
) -> dict[str, Any]:
    obj = _require_mapping(standard, label)
    _require_keys(obj, _EVIDENCE_STANDARD_KEYS, label)
    required_facts = _require_str_list(obj["required_facts"], f"{label}.required_facts", non_empty=strict)
    raw_kinds = obj["allowed_evidence_kinds"]
    if not isinstance(raw_kinds, list) or (strict and not raw_kinds):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label}.allowed_evidence_kinds 必须是非空数组")
    allowed_kinds = [
        _require_enum(kind, EVIDENCE_KINDS, f"{label}.allowed_evidence_kinds[{idx}]")
        for idx, kind in enumerate(raw_kinds)
    ]
    rule_check = _require_non_empty_str if strict else _require_optional_non_empty_str
    direct_rule = rule_check(obj["direct_rule"], f"{label}.direct_rule")
    partial_rule = rule_check(obj["partial_rule"], f"{label}.partial_rule")
    related_rule = rule_check(obj["related_rule"], f"{label}.related_rule")
    contradiction_rule = rule_check(obj["contradiction_rule"], f"{label}.contradiction_rule")

    raw_examples = obj["examples"]
    if not isinstance(raw_examples, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label}.examples 必须是数组")
    examples = [
        validate_evidence_example(ex, f"{label}.examples[{idx}]")
        for idx, ex in enumerate(raw_examples)
    ]
    seen_ex: set[str] = set()
    for ex in examples:
        if ex["example_id"] in seen_ex:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label}.examples 存在重复 example_id: {ex['example_id']}")
        seen_ex.add(ex["example_id"])

    return {
        "required_facts": required_facts,
        "allowed_evidence_kinds": allowed_kinds,
        "direct_rule": direct_rule,
        "partial_rule": partial_rule,
        "related_rule": related_rule,
        "contradiction_rule": contradiction_rule,
        "examples": examples,
    }


def validate_criterion(
    criterion: Any,
    sources_by_id: Mapping[str, Mapping[str, Any]],
    *,
    frozen: bool,
    label: str = "Criterion",
    allow_trait: bool = False,
) -> dict[str, Any]:
    obj = _require_mapping(criterion, label)
    _require_keys(obj, _CRITERION_KEYS, label)
    cid = validate_opaque_id(obj["criterion_id"], f"{label}.criterion_id")
    name = _require_non_empty_str(obj["name"], f"{label}.name")
    dimensions = (*DIMENSIONS, "trait") if allow_trait else DIMENSIONS
    dimension = _require_enum(obj["dimension"], dimensions, f"{label}.dimension")
    definition = _require_non_empty_str(obj["definition"], f"{label}.definition")
    level = _require_enum(obj["level"], LEVELS if frozen else DRAFT_LEVELS, f"{label}.level")
    decision_mode = _require_enum(
        obj["decision_mode"],
        DECISION_MODES if frozen else DRAFT_DECISION_MODES,
        f"{label}.decision_mode",
    )
    if dimension == "trait" and decision_mode != "interview_verify":
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 的 trait 判据仅支持 interview_verify")
    action = _require_optional_non_empty_str(obj["action"], f"{label}.action")
    obj_field = _require_optional_non_empty_str(obj["object"], f"{label}.object")
    qualifiers = _require_str_list(obj["qualifiers"], f"{label}.qualifiers", non_empty=False)
    evidence_standard = validate_evidence_standard(
        obj["evidence_standard"], strict=frozen, label=f"{label}.evidence_standard",
    )

    raw_refs = obj["source_refs"]
    if not isinstance(raw_refs, list) or not raw_refs:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label}.source_refs 必须是非空数组")
    source_refs = [
        validate_source_ref(ref, sources_by_id, f"{label}.source_refs[{idx}]")
        for idx, ref in enumerate(raw_refs)
    ]

    group_id = obj["group_id"]
    if group_id is not None:
        group_id = validate_opaque_id(group_id, f"{label}.group_id")

    external_cap = obj["external_capability_id"]
    if external_cap is not None:
        external_cap = validate_opaque_id(external_cap, f"{label}.external_capability_id")

    review_status = _require_enum(obj["review_status"], CRITERION_REVIEW_STATUSES, f"{label}.review_status")
    if frozen and review_status != "approved":
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"冻结判据 {cid} 的 review_status 必须为 approved")

    revision_note = _require_optional_non_empty_str(obj["revision_note"], f"{label}.revision_note")
    return {
        "criterion_id": cid,
        "name": name,
        "dimension": dimension,
        "definition": definition,
        "level": level,
        "decision_mode": decision_mode,
        "action": action,
        "object": obj_field,
        "qualifiers": qualifiers,
        "evidence_standard": evidence_standard,
        "source_refs": source_refs,
        "group_id": group_id,
        "external_capability_id": external_cap,
        "review_status": review_status,
        "revision_note": revision_note,
    }


def validate_criterion_group(
    group: Any,
    sources_by_id: Mapping[str, Mapping[str, Any]],
    valid_criterion_ids: set[str],
    *,
    frozen: bool,
    label: str = "CriterionGroup",
) -> dict[str, Any]:
    obj = _require_mapping(group, label)
    _require_keys(obj, _GROUP_KEYS, label)
    gid = validate_opaque_id(obj["group_id"], f"{label}.group_id")
    op_allowed = GROUP_OPERATORS if frozen else DRAFT_GROUP_OPERATORS
    op_code = "UNRESOLVED_GROUP" if (frozen and obj.get("operator") == "unresolved") else "SCHEMA_INVALID"
    operator = _require_enum(obj["operator"], op_allowed, f"{label}.operator", code=op_code)

    raw_cids = obj["criterion_ids"]
    if not isinstance(raw_cids, list) or len(raw_cids) < 2:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label}.criterion_ids 至少包含 2 个判据 ID")
    cids: list[str] = []
    seen: set[str] = set()
    for idx, cid in enumerate(raw_cids):
        valid_cid = validate_opaque_id(cid, f"{label}.criterion_ids[{idx}]")
        if valid_cid in seen:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", f"{label} 包含重复判据 ID: {valid_cid}")
        if valid_cid not in valid_criterion_ids:
            raise PolicyEvidenceError("UNKNOWN_CRITERION", f"{label} 引用了不存在的判据 ID: {valid_cid}")
        seen.add(valid_cid)
        cids.append(valid_cid)

    raw_refs = obj["source_refs"]
    if not isinstance(raw_refs, list) or not raw_refs:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label}.source_refs 必须是非空数组")
    source_refs = [
        validate_source_ref(ref, sources_by_id, f"{label}.source_refs[{idx}]")
        for idx, ref in enumerate(raw_refs)
    ]
    rationale = _require_non_empty_str(obj["rationale"], f"{label}.rationale")
    return {
        "group_id": gid,
        "operator": operator,
        "criterion_ids": cids,
        "source_refs": source_refs,
        "rationale": rationale,
    }


def validate_build_provenance(prov: Any, label: str = "BuildProvenance") -> dict[str, Any]:
    obj = _require_mapping(prov, label)
    _require_keys(obj, _PROVENANCE_KEYS, label)
    return {
        "provider": _require_non_empty_str(obj["provider"], f"{label}.provider"),
        "model_id": _require_non_empty_str(obj["model_id"], f"{label}.model_id"),
        "model_version": _require_optional_non_empty_str(obj["model_version"], f"{label}.model_version"),
        "prompt_version": _require_non_empty_str(obj["prompt_version"], f"{label}.prompt_version"),
        "source_bundle_sha256": _require_sha256(obj["source_bundle_sha256"], f"{label}.source_bundle_sha256"),
    }


def _validate_policy_index(value: Any, label: str, indexable_ids: set[str]) -> list[str]:
    criterion_ids = _require_str_list(value, label)
    if len(criterion_ids) != len(set(criterion_ids)):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 包含重复判据 ID")
    if not indexable_ids.issuperset(criterion_ids):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 包含未知判据 ID 或仅供面试核实的 trait 判据")
    return criterion_ids


def _validate_policy_background(
    value: Any, sources_by_id: Mapping[str, Mapping[str, Any]], label: str,
) -> dict[str, Any] | None:
    if value is None:
        return None
    background = _require_mapping(value, label)
    _require_keys(background, ("text", "source_refs"), label)
    raw_refs = background["source_refs"]
    if not isinstance(raw_refs, list) or not raw_refs:
        raise PolicyEvidenceError("SOURCE_INVALID", f"{label}.source_refs 必须是非空数组")
    return {
        "text": _require_non_empty_str(background["text"], f"{label}.text"),
        "source_refs": [
            validate_source_ref(ref, sources_by_id, f"{label}.source_refs[{idx}]")
            for idx, ref in enumerate(raw_refs)
        ],
    }


def validate_policy_draft(
    draft: Any, *, verify_hash: bool = True, allow_full_policy: bool = True,
) -> dict[str, Any]:
    obj = _require_mapping(draft, "PolicyDraft")
    schema_version = obj.get("schema_version")
    full_policy = schema_version == FULL_POLICY_DRAFT_SCHEMA_VERSION
    _require_keys(obj, _FULL_POLICY_DRAFT_KEYS if full_policy else _POLICY_DRAFT_KEYS, "PolicyDraft")
    if schema_version not in (POLICY_DRAFT_SCHEMA_VERSION, FULL_POLICY_DRAFT_SCHEMA_VERSION) or (
        full_policy and not allow_full_policy
    ):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"不支持的 draft schema_version: {obj['schema_version']!r}")
    draft_id = validate_opaque_id(obj["draft_id"], "PolicyDraft.draft_id")
    policy_id = validate_opaque_id(obj["policy_id"], "PolicyDraft.policy_id")
    base_version = obj["base_version"]
    if base_version is not None and (type(base_version) is not int or base_version < 1):
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicyDraft.base_version 必须为 null 或 >= 1 的整数")
    role_id = validate_opaque_id(obj["role_id"], "PolicyDraft.role_id")
    role_name = _require_non_empty_str(obj["role_name"], "PolicyDraft.role_name")
    profile_id = _require_optional_non_empty_str(obj["profile_id"], "PolicyDraft.profile_id")
    department = _require_optional_non_empty_str(obj["department"], "PolicyDraft.department")
    state = _require_enum(obj["state"], ("draft", "pending_review"), "PolicyDraft.state")

    raw_sources = obj["sources"]
    if not isinstance(raw_sources, list) or not raw_sources:
        raise PolicyEvidenceError("SOURCE_INVALID", "PolicyDraft.sources 必须是非空数组")
    sources: list[dict[str, Any]] = []
    sources_by_id: dict[str, dict[str, Any]] = {}
    for idx, src in enumerate(raw_sources):
        valid_src = validate_source_document(src, f"PolicyDraft.sources[{idx}]")
        if valid_src["source_id"] in sources_by_id:
            raise PolicyEvidenceError("SOURCE_INVALID", f"重复 source_id: {valid_src['source_id']}")
        sources_by_id[valid_src["source_id"]] = valid_src
        sources.append(valid_src)

    raw_criteria = obj["proposed_criteria"]
    if not isinstance(raw_criteria, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicyDraft.proposed_criteria 必须是数组")
    criteria: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for idx, item in enumerate(raw_criteria):
        valid_c = validate_criterion(
            item, sources_by_id, frozen=False, label=f"PolicyDraft.proposed_criteria[{idx}]", allow_trait=full_policy,
        )
        if full_policy and valid_c["review_status"] != "pending":
            raise PolicyEvidenceError("SCHEMA_INVALID", "1.1 草稿判据的 review_status 必须为 pending")
        if valid_c["criterion_id"] in seen_cids:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", f"重复判据 ID: {valid_c['criterion_id']}")
        seen_cids.add(valid_c["criterion_id"])
        criteria.append(valid_c)

    raw_groups = obj["proposed_groups"]
    if not isinstance(raw_groups, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicyDraft.proposed_groups 必须是数组")
    groups: list[dict[str, Any]] = []
    seen_gids: set[str] = set()
    for idx, grp in enumerate(raw_groups):
        valid_g = validate_criterion_group(
            grp, sources_by_id, seen_cids, frozen=False, label=f"PolicyDraft.proposed_groups[{idx}]",
        )
        if valid_g["group_id"] in seen_gids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"重复 group_id: {valid_g['group_id']}")
        seen_gids.add(valid_g["group_id"])
        groups.append(valid_g)

    for crit in criteria:
        if crit["group_id"] is not None and crit["group_id"] not in seen_gids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"判据 {crit['criterion_id']} 引用未知 group_id: {crit['group_id']}")

    raw_issues = obj["issues"]
    if not isinstance(raw_issues, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicyDraft.issues 必须是数组")
    issues: list[dict[str, Any]] = []
    seen_iids: set[str] = set()
    for idx, issue in enumerate(raw_issues):
        iobj = _require_mapping(issue, f"PolicyDraft.issues[{idx}]")
        _require_keys(iobj, _POLICY_ISSUE_KEYS, f"PolicyDraft.issues[{idx}]")
        iid = validate_opaque_id(iobj["issue_id"], f"PolicyDraft.issues[{idx}].issue_id")
        if iid in seen_iids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"重复 issue_id: {iid}")
        seen_iids.add(iid)
        raw_irefs = iobj["source_refs"]
        if not isinstance(raw_irefs, list):
            raise PolicyEvidenceError("SOURCE_INVALID", f"PolicyDraft.issues[{idx}].source_refs 必须是数组")
        irefs = [
            validate_source_ref(r, sources_by_id, f"PolicyDraft.issues[{idx}].source_refs[{r_idx}]")
            for r_idx, r in enumerate(raw_irefs)
        ]
        issues.append({
            "issue_id": iid,
            "kind": _require_non_empty_str(iobj["kind"], f"PolicyDraft.issues[{idx}].kind"),
            "message": _require_non_empty_str(iobj["message"], f"PolicyDraft.issues[{idx}].message"),
            "source_refs": irefs,
        })

    provenance = validate_build_provenance(obj["build_provenance"], "PolicyDraft.build_provenance")
    draft_sha256 = _require_sha256(obj["draft_sha256"], "PolicyDraft.draft_sha256")
    validated = {
        "schema_version": schema_version,
        "draft_id": draft_id,
        "policy_id": policy_id,
        "base_version": base_version,
        "role_id": role_id,
        "role_name": role_name,
        "profile_id": profile_id,
        "department": department,
        "sources": sources,
        "proposed_criteria": criteria,
        "proposed_groups": groups,
        "issues": issues,
        "draft_sha256": draft_sha256,
        "build_provenance": provenance,
        "state": state,
    }
    if full_policy:
        for field in POLICY_BACKGROUND_FIELDS:
            key = f"proposed_{field}"
            validated[key] = _validate_policy_background(obj[key], sources_by_id, f"PolicyDraft.{key}")
        indexable_cids = {criterion["criterion_id"] for criterion in criteria if criterion["dimension"] != "trait"}
        for field in ("proposed_hard_filter_ids", "proposed_red_line_ids"):
            validated[field] = _validate_policy_index(obj[field], f"PolicyDraft.{field}", indexable_cids)

    if verify_hash and compute_draft_hash(validated) != draft_sha256:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "PolicyDraft 的 draft_sha256 校验失败")
    return validated


def validate_policy_snapshot(
    snapshot: Any,
    *,
    verify_hash: bool = True,
    allow_full_policy: bool = True,
    allow_policy_v2: bool = True,
) -> dict[str, Any]:
    """严格校验冻结 Policy 快照（schema、审批状态、来源区间、组引用与不可变 hash）。"""
    obj = _require_mapping(snapshot, "PolicySnapshot")
    schema_version = obj.get("schema_version")
    if schema_version == POLICY_V2_SCHEMA_VERSION:
        if not allow_policy_v2:
            raise PolicyEvidenceError("SCHEMA_INVALID", "此入口尚不支持 Policy 2.0")
        from .policy_v2 import validate_policy_v2_snapshot

        return validate_policy_v2_snapshot(obj, verify_hash=verify_hash)
    full_policy = schema_version == FULL_POLICY_SCHEMA_VERSION
    _require_keys(obj, _FULL_POLICY_SNAPSHOT_KEYS if full_policy else _POLICY_SNAPSHOT_KEYS, "PolicySnapshot")
    if schema_version not in (POLICY_SCHEMA_VERSION, FULL_POLICY_SCHEMA_VERSION) or (
        full_policy and not allow_full_policy
    ):
        raise PolicyEvidenceError("SCHEMA_INVALID", f"不支持的 policy schema_version: {obj['schema_version']!r}")
    if obj["state"] != "frozen":
        raise PolicyEvidenceError("POLICY_NOT_FROZEN", f"Policy 状态必须为 frozen，当前: {obj['state']!r}")

    policy_id = validate_opaque_id(obj["policy_id"], "PolicySnapshot.policy_id")
    version = obj["version"]
    if type(version) is not int or version < 1:
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicySnapshot.version 必须是 >= 1 的整数")
    role_id = validate_opaque_id(obj["role_id"], "PolicySnapshot.role_id")
    role_name = _require_non_empty_str(obj["role_name"], "PolicySnapshot.role_name")
    profile_id = _require_optional_non_empty_str(obj["profile_id"], "PolicySnapshot.profile_id")
    department = _require_optional_non_empty_str(obj["department"], "PolicySnapshot.department")

    raw_sources = obj["sources"]
    if not isinstance(raw_sources, list) or not raw_sources:
        raise PolicyEvidenceError("SOURCE_INVALID", "PolicySnapshot.sources 必须是非空数组")
    sources: list[dict[str, Any]] = []
    sources_by_id: dict[str, dict[str, Any]] = {}
    for idx, src in enumerate(raw_sources):
        valid_src = validate_source_document(src, f"PolicySnapshot.sources[{idx}]")
        if valid_src["source_id"] in sources_by_id:
            raise PolicyEvidenceError("SOURCE_INVALID", f"重复 source_id: {valid_src['source_id']}")
        sources_by_id[valid_src["source_id"]] = valid_src
        sources.append(valid_src)

    raw_criteria = obj["criteria"]
    if not isinstance(raw_criteria, list) or not raw_criteria:
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicySnapshot.criteria 必须是非空数组")
    criteria: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for idx, item in enumerate(raw_criteria):
        valid_c = validate_criterion(
            item, sources_by_id, frozen=True, label=f"PolicySnapshot.criteria[{idx}]", allow_trait=full_policy,
        )
        if valid_c["criterion_id"] in seen_cids:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", f"重复判据 ID: {valid_c['criterion_id']}")
        seen_cids.add(valid_c["criterion_id"])
        criteria.append(valid_c)

    raw_groups = obj["groups"]
    if not isinstance(raw_groups, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicySnapshot.groups 必须是数组")
    groups: list[dict[str, Any]] = []
    seen_gids: set[str] = set()
    for idx, grp in enumerate(raw_groups):
        valid_g = validate_criterion_group(
            grp, sources_by_id, seen_cids, frozen=True, label=f"PolicySnapshot.groups[{idx}]",
        )
        if valid_g["group_id"] in seen_gids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"重复 group_id: {valid_g['group_id']}")
        seen_gids.add(valid_g["group_id"])
        groups.append(valid_g)

    for crit in criteria:
        if crit["group_id"] is not None and crit["group_id"] not in seen_gids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"判据 {crit['criterion_id']} 引用未知 group_id: {crit['group_id']}")

    raw_exclusions = obj["exclusions"]
    if not isinstance(raw_exclusions, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "PolicySnapshot.exclusions 必须是数组")
    exclusions: list[dict[str, Any]] = []
    for idx, ex in enumerate(raw_exclusions):
        eobj = _require_mapping(ex, f"PolicySnapshot.exclusions[{idx}]")
        _require_keys(eobj, _EXCLUSION_KEYS, f"PolicySnapshot.exclusions[{idx}]")
        exclusions.append({
            "source_ref": validate_source_ref(eobj["source_ref"], sources_by_id, f"PolicySnapshot.exclusions[{idx}].source_ref"),
            "reason": _require_non_empty_str(eobj["reason"], f"PolicySnapshot.exclusions[{idx}].reason"),
            "reviewed_by": _require_non_empty_str(eobj["reviewed_by"], f"PolicySnapshot.exclusions[{idx}].reviewed_by"),
            "reviewed_at": _require_rfc3339(eobj["reviewed_at"], f"PolicySnapshot.exclusions[{idx}].reviewed_at"),
        })

    aobj = _require_mapping(obj["approval"], "PolicySnapshot.approval")
    _require_keys(aobj, _APPROVAL_KEYS, "PolicySnapshot.approval")
    approval = {
        "approval_id": validate_opaque_id(aobj["approval_id"], "PolicySnapshot.approval.approval_id"),
        "reviewed_by": _require_non_empty_str(aobj["reviewed_by"], "PolicySnapshot.approval.reviewed_by"),
        "reviewed_at": _require_rfc3339(aobj["reviewed_at"], "PolicySnapshot.approval.reviewed_at"),
        "draft_sha256": _require_sha256(aobj["draft_sha256"], "PolicySnapshot.approval.draft_sha256"),
    }

    provenance = validate_build_provenance(obj["build_provenance"], "PolicySnapshot.build_provenance")
    snapshot_sha256 = _require_sha256(obj["snapshot_sha256"], "PolicySnapshot.snapshot_sha256")
    validated = {
        "schema_version": schema_version,
        "policy_id": policy_id,
        "version": version,
        "role_id": role_id,
        "role_name": role_name,
        "profile_id": profile_id,
        "department": department,
        "state": "frozen",
        "sources": sources,
        "criteria": criteria,
        "groups": groups,
        "exclusions": exclusions,
        "approval": approval,
        "build_provenance": provenance,
        "snapshot_sha256": snapshot_sha256,
    }
    if full_policy:
        for field in POLICY_BACKGROUND_FIELDS:
            validated[field] = _require_optional_non_empty_str(obj[field], f"PolicySnapshot.{field}")
        indexable_cids = {criterion["criterion_id"] for criterion in criteria if criterion["dimension"] != "trait"}
        for field in _FULL_POLICY_INDEX_FIELDS:
            validated[field] = _validate_policy_index(obj[field], f"PolicySnapshot.{field}", indexable_cids)

    if verify_hash and compute_snapshot_hash(validated) != snapshot_sha256:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "PolicySnapshot 的 snapshot_sha256 校验失败（快照可能已被篡改）")
    return validated


_PLACEHOLDER_REVIEWERS = frozenset({
    "REPLACE_WITH_REVIEWER_ID",
    "PENDING",
    "TODO",
    "TBD",
})


def _is_placeholder_text(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    if stripped.upper() in _PLACEHOLDER_REVIEWERS:
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    if stripped.startswith(("请填写", "请人工", "TODO", "REPLACE_WITH_")):
        return True
    return False


def _validate_full_policy_review_fields(
    review: Mapping[str, Any],
    draft: Mapping[str, Any],
    sources_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    backgrounds = _require_mapping(review["background_decisions"], "ReviewDecision.background_decisions")
    _require_keys(backgrounds, POLICY_BACKGROUND_FIELDS, "ReviewDecision.background_decisions")
    validated: dict[str, Any] = {"background_decisions": {}}
    for field in POLICY_BACKGROUND_FIELDS:
        label = f"ReviewDecision.background_decisions.{field}"
        decision = _require_mapping(backgrounds[field], label)
        _require_keys(decision, ("action", "background", "reason"), label)
        action, reason = _validate_full_policy_action(decision, REVIEW_ACTIONS, label)
        background = _validate_policy_background(decision["background"], sources_by_id, f"{label}.background")
        if action == "approve" and background != draft[f"proposed_{field}"]:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label} 修改草稿内容时必须选择 revise 或 exclude")
        if (action == "exclude" and background is not None) or (action == "revise" and background is None):
            raise PolicyEvidenceError("SCHEMA_INVALID", f"{label} 排除时背景须为 null，修订时须附背景及来源")
        validated["background_decisions"][field] = {"action": action, "background": background, "reason": reason}

    for name in POLICY_INDEX_NAMES:
        key = f"{name}_review"
        label = f"ReviewDecision.{key}"
        decision = _require_mapping(review[key], label)
        _require_keys(decision, ("action", "criterion_ids", "reason"), label)
        action, reason = _validate_full_policy_action(decision, ("approve", "revise"), label)
        criterion_ids = _require_str_list(decision["criterion_ids"], f"{label}.criterion_ids")
        if action == "approve" and criterion_ids != draft[f"proposed_{name}_ids"]:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label} 修改草稿索引时必须选择 revise")
        validated[key] = {"action": action, "criterion_ids": criterion_ids, "reason": reason}
    return validated


def _validate_full_policy_action(
    decision: Mapping[str, Any], allowed_actions: Sequence[str], label: str,
) -> tuple[str, str | None]:
    raw_action = decision["action"]
    if raw_action is None or raw_action == "pending":
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label} 尚未人工审批")
    action = _require_enum(raw_action, allowed_actions, f"{label}.action")
    reason = _require_optional_non_empty_str(decision["reason"], f"{label}.reason")
    if action != "approve" and (not reason or _is_placeholder_text(reason)):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"{label} 修订或排除时必须填写有效理由")
    return action, reason


def validate_review_decision(review: Any, draft: Mapping[str, Any]) -> dict[str, Any]:
    """校验人工审批记录与指定 Draft 的完整性与绑定关系。"""
    obj = _require_mapping(review, "ReviewDecision")
    addition_keys = tuple(key for key in _POLICY_REVIEW_ADDITIONS if key in obj)
    full_policy = draft["schema_version"] == FULL_POLICY_DRAFT_SCHEMA_VERSION
    keys = _FULL_POLICY_REVIEW_KEYS if full_policy else _POLICY_REVIEW_KEYS
    _require_keys(obj, (*keys, *addition_keys), "ReviewDecision")
    additions = {}
    for key in addition_keys:
        items = obj[key]
        if not isinstance(items, list):
            raise PolicyEvidenceError("SCHEMA_INVALID", f"ReviewDecision.{key} 必须是数组")
        additions[key] = [
            dict(_require_mapping(item, f"ReviewDecision.{key}[{idx}]"))
            for idx, item in enumerate(items)
        ]
    schema_version = FULL_POLICY_REVIEW_SCHEMA_VERSION if full_policy else POLICY_REVIEW_SCHEMA_VERSION
    if obj["schema_version"] != schema_version:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"不支持的 review schema_version: {obj['schema_version']!r}")
    draft_id = validate_opaque_id(obj["draft_id"], "ReviewDecision.draft_id")
    if draft_id != draft["draft_id"]:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "ReviewDecision.draft_id 与草稿不匹配")
    draft_sha256 = _require_sha256(obj["draft_sha256"], "ReviewDecision.draft_sha256")
    if draft_sha256 != draft["draft_sha256"]:
        raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "ReviewDecision.draft_sha256 与草稿指纹不匹配")
    reviewed_by = _require_non_empty_str(obj["reviewed_by"], "ReviewDecision.reviewed_by", code="REVIEW_INCOMPLETE")
    if _is_placeholder_text(reviewed_by):
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"审核人不能为占位值: {reviewed_by!r}")
    reviewed_at = _require_rfc3339(obj["reviewed_at"], "ReviewDecision.reviewed_at", code="REVIEW_INCOMPLETE")

    sources_by_id = {s["source_id"]: s for s in draft["sources"]}

    raw_decisions = obj["decisions"]
    if not isinstance(raw_decisions, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "ReviewDecision.decisions 必须是数组")
    decisions: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for idx, dec in enumerate(raw_decisions):
        dobj = _require_mapping(dec, f"ReviewDecision.decisions[{idx}]")
        _require_keys(dobj, _CRITERION_DECISION_KEYS, f"ReviewDecision.decisions[{idx}]")
        cid = validate_opaque_id(dobj["criterion_id"], f"ReviewDecision.decisions[{idx}].criterion_id")
        if cid in seen_cids:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", f"审批记录存在重复判据决策: {cid}")
        seen_cids.add(cid)
        raw_action = dobj["action"]
        if raw_action == "pending" or raw_action is None:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"判据 {cid} 尚未由人工做出审批决定")
        action = _require_enum(raw_action, REVIEW_ACTIONS, f"ReviewDecision.decisions[{idx}].action")
        revised = dobj["revised_criterion"]
        if action == "revise" and revised is None:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"判据 {cid} 为 revise 但缺少 revised_criterion")
        if action != "revise" and revised is not None:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"判据 {cid} 为 {action} 时 revised_criterion 必须为 null")
        reason = _require_optional_non_empty_str(dobj["reason"], f"ReviewDecision.decisions[{idx}].reason")
        if action in ("revise", "exclude"):
            if not reason or _is_placeholder_text(reason):
                raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"判据 {cid} 为 {action} 时必须填写有效人工理由")
        decisions.append({
            "criterion_id": cid,
            "action": action,
            "revised_criterion": dict(_require_mapping(revised, "revised_criterion")) if action == "revise" else None,
            "reason": reason,
        })

    draft_cids = {c["criterion_id"] for c in draft["proposed_criteria"]}
    missing_cids = sorted(draft_cids - seen_cids)
    extra_cids = sorted(seen_cids - draft_cids)
    if missing_cids:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"草稿判据未全量审批，缺少: {', '.join(missing_cids)}")
    if extra_cids:
        raise PolicyEvidenceError("UNKNOWN_CRITERION", f"审批包含草稿中不存在的判据: {', '.join(extra_cids)}")

    raw_gdecs = obj["group_decisions"]
    if not isinstance(raw_gdecs, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "ReviewDecision.group_decisions 必须是数组")
    group_decisions: list[dict[str, Any]] = []
    seen_gids: set[str] = set()
    for idx, gdec in enumerate(raw_gdecs):
        gobj = _require_mapping(gdec, f"ReviewDecision.group_decisions[{idx}]")
        _require_keys(gobj, _GROUP_DECISION_KEYS, f"ReviewDecision.group_decisions[{idx}]")
        gid = validate_opaque_id(gobj["group_id"], f"ReviewDecision.group_decisions[{idx}].group_id")
        if gid in seen_gids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"审批记录存在重复组合决策: {gid}")
        seen_gids.add(gid)
        raw_gaction = gobj["action"]
        if raw_gaction == "pending" or raw_gaction is None:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"组合 {gid} 尚未由人工做出审批决定")
        action = _require_enum(raw_gaction, REVIEW_ACTIONS, f"ReviewDecision.group_decisions[{idx}].action")
        revised_group = gobj["revised_group"]
        if action == "revise" and revised_group is None:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"组合 {gid} 为 revise 但缺少 revised_group")
        if action != "revise" and revised_group is not None:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"组合 {gid} 为 {action} 时 revised_group 必须为 null")
        reason = _require_optional_non_empty_str(gobj["reason"], f"ReviewDecision.group_decisions[{idx}].reason")
        if action in ("revise", "exclude"):
            if not reason or _is_placeholder_text(reason):
                raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"组合 {gid} 为 {action} 时必须填写有效人工理由")
        group_decisions.append({
            "group_id": gid,
            "action": action,
            "revised_group": dict(_require_mapping(revised_group, "revised_group")) if action == "revise" else None,
            "reason": reason,
        })

    draft_gids = {g["group_id"] for g in draft["proposed_groups"]}
    missing_gids = sorted(draft_gids - seen_gids)
    extra_gids = sorted(seen_gids - draft_gids)
    if missing_gids:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"草稿组合未全量审批，缺少: {', '.join(missing_gids)}")
    if extra_gids:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"审批包含草稿中不存在的组合: {', '.join(extra_gids)}")

    draft_issues_by_id = {i["issue_id"]: i for i in draft["issues"]}

    raw_ires = obj["issue_resolutions"]
    if not isinstance(raw_ires, list):
        raise PolicyEvidenceError("SCHEMA_INVALID", "ReviewDecision.issue_resolutions 必须是数组")
    issue_resolutions: list[dict[str, Any]] = []
    seen_iids: set[str] = set()
    for idx, ires in enumerate(raw_ires):
        iobj = _require_mapping(ires, f"ReviewDecision.issue_resolutions[{idx}]")
        _require_keys(iobj, _ISSUE_RESOLUTION_KEYS, f"ReviewDecision.issue_resolutions[{idx}]")
        iid = validate_opaque_id(iobj["issue_id"], f"ReviewDecision.issue_resolutions[{idx}].issue_id")
        if iid in seen_iids:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"审批记录存在重复 issue 处理: {iid}")
        seen_iids.add(iid)
        raw_iaction = iobj["action"]
        if raw_iaction == "pending" or raw_iaction is None:
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"待核实事项 {iid} 尚未由人工处理")
        action = _require_enum(raw_iaction, ISSUE_ACTIONS, f"ReviewDecision.issue_resolutions[{idx}].action")
        reason = _require_non_empty_str(iobj["reason"], f"ReviewDecision.issue_resolutions[{idx}].reason", code="REVIEW_INCOMPLETE")
        if _is_placeholder_text(reason):
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"待核实事项 {iid} 的处理理由不能为模板占位语")
        raw_refs = iobj["source_refs"]
        if not isinstance(raw_refs, list):
            raise PolicyEvidenceError("SOURCE_INVALID", f"ReviewDecision.issue_resolutions[{idx}].source_refs 必须是数组")
        refs = [
            validate_source_ref(r, sources_by_id, f"ReviewDecision.issue_resolutions[{idx}].source_refs[{r_idx}]")
            for r_idx, r in enumerate(raw_refs)
        ]
        # 排除操作必须绑定原 issue 的全部来源引用，防止丢失排除追溯记录
        if action == "exclude" and iid in draft_issues_by_id:
            orig_refs = draft_issues_by_id[iid]["source_refs"]
            if orig_refs:
                provided_keys = {(r["source_id"], r["start"], r["end"]) for r in refs}
                required_keys = {(r["source_id"], r["start"], r["end"]) for r in orig_refs}
                if not required_keys.issubset(provided_keys):
                    raise PolicyEvidenceError(
                        "REVIEW_INCOMPLETE",
                        f"排除待核实事项 {iid} 时必须保留原 issue 的全部 source_refs，不得留空或丢弃来源追溯",
                    )
        issue_resolutions.append({
            "issue_id": iid,
            "action": action,
            "reason": reason,
            "source_refs": refs,
        })

    draft_iids = set(draft_issues_by_id.keys())
    missing_iids = sorted(draft_iids - seen_iids)
    extra_iids = sorted(seen_iids - draft_iids)
    if missing_iids:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"存在未处理的草稿 issue，禁止冻结: {', '.join(missing_iids)}")
    if extra_iids:
        raise PolicyEvidenceError("SCHEMA_INVALID", f"审批包含草稿中不存在的 issue: {', '.join(extra_iids)}")

    full_policy_fields = _validate_full_policy_review_fields(obj, draft, sources_by_id) if full_policy else {}
    return {
        "schema_version": schema_version,
        "draft_id": draft_id,
        "draft_sha256": draft_sha256,
        "reviewed_by": reviewed_by,
        "decisions": decisions,
        "group_decisions": group_decisions,
        "issue_resolutions": issue_resolutions,
        "reviewed_at": reviewed_at,
        **additions,
        **full_policy_fields,
    }
