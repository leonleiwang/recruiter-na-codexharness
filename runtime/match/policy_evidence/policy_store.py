"""Policy 审核冻结、不可变本地存储与严格只读加载（§5 / §6 / §10）。

核心不变式：
1. 冻结版本写入 versions/NNNN.json，拒绝覆盖，作为唯一真源。
2. 所有路径必须在 store root 工作区内（防路径越界）。
3. 并发审批使用 expected_base_version + 互斥锁文件保护，冲突显式报错。
4. 运行时加载必须显式指定 version（可选校验 expected_sha256），禁止运行中隐式读 latest。
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
from typing import Any, Iterator, Protocol
import uuid

from .contracts import (
    FULL_POLICY_DRAFT_SCHEMA_VERSION,
    FULL_POLICY_SCHEMA_VERSION,
    POLICY_V2_SCHEMA_VERSION,
    POLICY_BACKGROUND_FIELDS,
    POLICY_INDEX_NAMES,
    POLICY_SCHEMA_VERSION,
    PolicyEvidenceError,
    compute_snapshot_hash,
    generate_opaque_id,
    parse_strict_json,
    sha256_json,
    validate_criterion,
    validate_criterion_group,
    validate_opaque_id,
    validate_policy_draft,
    validate_policy_snapshot,
    validate_review_decision,
)
from .source import OR_MARKER_RE, contains_sensitive_text, has_substantive_text, policy_source_clauses, uncovered_spans
from .alternatives import OR_REVIEW_KINDS, classify_alternatives, compatible_alternative_members, has_alternative_risk


class PolicyStore(Protocol):
    """可替换的 Policy 存储协议（MVP 使用 LocalJsonPolicyStore，未来可接数据库）。"""

    def save_draft(self, draft: Mapping[str, Any]) -> Path:
        ...

    def load_draft(self, policy_id: str, draft_id: str) -> dict[str, Any]:
        ...

    def save_frozen_snapshot(
        self,
        snapshot: Mapping[str, Any],
        review: Mapping[str, Any],
        *,
        expected_base_version: int | None,
        draft: Mapping[str, Any] | None = None,
        jd_ir: Mapping[str, Any] | None = None,
        validation: Mapping[str, Any] | None = None,
        review_kind: str | None = None,
    ) -> Path:
        ...

    def load_snapshot(
        self,
        policy_id: str,
        *,
        version: int,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        ...

    def list_versions(self, policy_id: str) -> list[int]:
        ...


def _atomic_write_json(target: Path, payload: Mapping[str, Any], *, allow_overwrite: bool) -> None:
    """临时文件 → flush + fsync → 原子 replace；不可变文件拒绝覆盖。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not allow_overwrite and target.exists():
        raise PolicyEvidenceError("VERSION_CONFLICT", f"目标不可变文件已存在，拒绝覆盖: {target.name}")

    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8")
    tmp_name = f".{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    tmp_path = target.parent / tmp_name
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if not allow_overwrite:
            # 再次核对防竞态覆盖
            if target.exists():
                raise PolicyEvidenceError("VERSION_CONFLICT", f"并发冲突：目标版本已存在 {target.name}")
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class LocalJsonPolicyStore:
    """本地 JSON 不可变快照存储（§6）。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def _safe_path(self, *parts: str) -> Path:
        candidate = self.root.joinpath(*parts).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise PolicyEvidenceError("PATH_TRAVERSAL", f"非法路径越界: {'/'.join(parts)}") from exc
        return candidate

    def _policy_dir(self, policy_id: str) -> Path:
        valid_pid = validate_opaque_id(policy_id, "policy_id", code="PATH_TRAVERSAL")
        return self._safe_path(valid_pid)

    @contextmanager
    def _policy_lock(self, policy_id: str) -> Iterator[None]:
        pdir = self._policy_dir(policy_id)
        pdir.mkdir(parents=True, exist_ok=True)
        lock_path = self._safe_path(policy_id, ".freeze.lock")
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise PolicyEvidenceError("VERSION_CONFLICT", f"Policy {policy_id} 正在被并发审批，请稍后重试") from exc
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            yield
        finally:
            try:
                lock_path.unlink()
            except OSError:
                pass

    def list_versions(self, policy_id: str) -> list[int]:
        vdir = self._safe_path(validate_opaque_id(policy_id, "policy_id", code="PATH_TRAVERSAL"), "versions")
        if not vdir.exists():
            return []
        versions: list[int] = []
        for entry in vdir.iterdir():
            if entry.is_file() and entry.suffix == ".json" and entry.stem.isdigit():
                versions.append(int(entry.stem))
        return sorted(versions)

    def save_draft(self, draft: Mapping[str, Any]) -> Path:
        valid = validate_policy_draft(draft, verify_hash=True)
        pid = valid["policy_id"]
        did = valid["draft_id"]
        target = self._safe_path(pid, "drafts", f"{did}.json")
        _atomic_write_json(target, valid, allow_overwrite=True)
        return target

    def load_draft(self, policy_id: str, draft_id: str) -> dict[str, Any]:
        pid = validate_opaque_id(policy_id, "policy_id", code="PATH_TRAVERSAL")
        did = validate_opaque_id(draft_id, "draft_id", code="PATH_TRAVERSAL")
        target = self._safe_path(pid, "drafts", f"{did}.json")
        if not target.exists():
            raise FileNotFoundError(f"未找到草稿: {pid}/{did}")
        parsed = parse_strict_json(target.read_bytes())
        return validate_policy_draft(parsed, verify_hash=True)

    def _rebuild_index(self, policy_id: str) -> dict[str, Any]:
        versions = self.list_versions(policy_id)
        entries: list[dict[str, Any]] = []
        for ver in versions:
            snap = self.load_snapshot(policy_id, version=ver)
            entries.append({
                "version": snap["version"],
                "snapshot_sha256": snap["snapshot_sha256"],
                "role_id": snap["role_id"],
                "role_name": snap["role_name"],
                "profile_id": snap["profile_id"],
                "approved_by": snap["approval"]["reviewed_by"],
                "approved_at": snap["approval"]["reviewed_at"],
            })
        index_doc = {
            "policy_id": policy_id,
            "latest_version": versions[-1] if versions else None,
            "versions": entries,
        }
        index_path = self._safe_path(policy_id, "index.json")
        _atomic_write_json(index_path, index_doc, allow_overwrite=True)
        return index_doc

    def save_frozen_snapshot(
        self,
        snapshot: Mapping[str, Any],
        review: Mapping[str, Any],
        *,
        expected_base_version: int | None,
        draft: Mapping[str, Any] | None = None,
        jd_ir: Mapping[str, Any] | None = None,
        validation: Mapping[str, Any] | None = None,
        review_kind: str | None = None,
    ) -> Path:
        is_v2 = isinstance(snapshot, Mapping) and snapshot.get("schema_version") == POLICY_V2_SCHEMA_VERSION
        if is_v2 and (draft is None or jd_ir is None or validation is None or review_kind is None):
            raise PolicyEvidenceError("REVIEW_INCOMPLETE", "保存 Policy 2.0 须提供原草稿、JD IR、校验报告及明确复核用途")
        valid_snap = validate_policy_snapshot(snapshot)
        if is_v2:
            from .policy_v2_review import assemble_v2_snapshot

            approved = assemble_v2_snapshot(draft, jd_ir, validation, review, review_kind=review_kind,
                                            expected_base_version=expected_base_version)
            if approved != valid_snap:
                raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "审批材料重建的 Policy 2.0 与待保存快照不一致")
        if valid_snap["schema_version"] == FULL_POLICY_SCHEMA_VERSION:
            if draft is None:
                raise PolicyEvidenceError("REVIEW_INCOMPLETE", "保存 Policy 1.1 须提供已签批的原草稿")
            # 直接调用存储接口时也必须能用原草稿和审批记录重建同一快照。
            approved = freeze_policy(draft, review=review, expected_base_version=expected_base_version)
            if approved["snapshot_sha256"] != valid_snap["snapshot_sha256"]:
                raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "审批记录生成的 Policy 1.1 与待保存快照不匹配")
        pid = valid_snap["policy_id"]
        target_version = valid_snap["version"]

        with self._policy_lock(pid):
            existing = self.list_versions(pid)
            current_latest = existing[-1] if existing else None
            if expected_base_version != current_latest:
                raise PolicyEvidenceError(
                    "VERSION_CONFLICT",
                    f"版本并发冲突：expected_base_version={expected_base_version}，当前最新={current_latest}",
                    details={"expected_base_version": expected_base_version, "current_latest": current_latest},
                )
            expected_next = (current_latest or 0) + 1
            if target_version != expected_next:
                raise PolicyEvidenceError(
                    "VERSION_CONFLICT",
                    f"目标版本号 {target_version} 与预期递增版本 {expected_next} 不一致",
                )

            ver_path = self._safe_path(pid, "versions", f"{target_version:04d}.json")
            rev_path = self._safe_path(pid, "reviews", f"{valid_snap['approval']['approval_id']}.json")
            if ver_path.exists():
                raise PolicyEvidenceError("VERSION_CONFLICT", f"目标不可变版本已存在: {ver_path.name}")

            if is_v2:
                inputs_path = self._safe_path(pid, "review_inputs", f"{valid_snap['approval']['approval_id']}.json")
                inputs = {"draft": draft, "jd_ir": jd_ir, "validation": validation}
                if inputs_path.exists():
                    if parse_strict_json(inputs_path.read_bytes()) != inputs:
                        raise PolicyEvidenceError("VERSION_CONFLICT", "归档审批输入冲突，拒绝覆盖")
                else:
                    _atomic_write_json(inputs_path, inputs, allow_overwrite=False)
            # 写入中断恢复：若同审批记录已落盘但版本快照尚未写入，校验内容一致后允许幂等续写
            if rev_path.exists():
                existing_review = parse_strict_json(rev_path.read_bytes())
                if sha256_json(existing_review) != sha256_json(review):
                    raise PolicyEvidenceError("VERSION_CONFLICT", f"审批记录冲突，拒绝覆盖: {rev_path.name}")
            else:
                _atomic_write_json(rev_path, review, allow_overwrite=False)

            _atomic_write_json(ver_path, valid_snap, allow_overwrite=False)
            try:
                self._rebuild_index(pid)
            except OSError:
                # index.json 为可重建缓存，其写入失败不应把已提交的不可变版本误报为失败
                pass
            return ver_path

    def load_snapshot(
        self,
        policy_id: str,
        *,
        version: int,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        pid = validate_opaque_id(policy_id, "policy_id", code="PATH_TRAVERSAL")
        if type(version) is not int or version < 1:
            raise PolicyEvidenceError("SCHEMA_INVALID", "加载 Policy 必须显式指定 >= 1 的整数 version")
        ver_path = self._safe_path(pid, "versions", f"{version:04d}.json")
        if not ver_path.exists():
            raise FileNotFoundError(f"未找到冻结 Policy 快照: {pid} v{version}")
        parsed = parse_strict_json(ver_path.read_bytes())
        snap = validate_policy_snapshot(parsed, verify_hash=True)
        if snap["policy_id"] != pid or snap["version"] != version:
            raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "快照内容与存储路径 policy_id/version 不一致")
        if expected_sha256 is not None and snap["snapshot_sha256"] != expected_sha256:
            raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "快照指纹与请求指定的 expected_sha256 不匹配")
        if snap["schema_version"] == POLICY_V2_SCHEMA_VERSION:
            from .policy_v2_review import assemble_v2_snapshot

            name = f"{snap['approval']['approval_id']}.json"
            try:
                inputs = parse_strict_json(self._safe_path(pid, "review_inputs", name).read_bytes())
                review = parse_strict_json(self._safe_path(pid, "reviews", name).read_bytes())
                rebuilt = assemble_v2_snapshot(inputs["draft"], inputs["jd_ir"], inputs["validation"], review,
                                                review_kind=snap["approval"]["review_kind"])
            except (FileNotFoundError, KeyError, TypeError) as exc:
                raise PolicyEvidenceError("SOURCE_INVALID", "Policy 2.0 的归档复核材料缺失或无效") from exc
            if rebuilt != snap:
                raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "Policy 2.0 与归档复核材料不一致")
        return snap


def _covers_source_ref(ref: Mapping[str, Any], citations: list[dict[str, Any]]) -> bool:
    start, end = ref["start"], ref["end"]
    same_source = [(c["start"], c["end"]) for c in citations if c["source_id"] == ref["source_id"]]
    return not any(
        has_substantive_text(ref["quote"][left - start:right - start], starts_clause=left == start)
        for left, right in uncovered_spans(start, end, same_source)
    )


def _validate_issue_outcomes(
    draft_issues: Mapping[str, dict[str, Any]],
    resolutions: list[dict[str, Any]],
    criteria: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    *,
    full_policy: bool = False,
) -> None:
    criterion_refs = [ref for criterion in criteria for ref in criterion["source_refs"]]
    criteria_by_id = {criterion["criterion_id"]: criterion for criterion in criteria}
    for resolution in resolutions:
        issue = draft_issues[resolution["issue_id"]]
        refs = issue["source_refs"]
        if issue["kind"] == "uncovered_clause" and resolution["action"] == "resolve":
            if not refs or not all(_covers_source_ref(ref, criterion_refs) for ref in refs):
                raise PolicyEvidenceError(
                    "REVIEW_INCOMPLETE",
                    f"待核实事项 {issue['issue_id']} 须补齐引用原条款的判据，或明确排除",
                )
            if full_policy and any(
                OR_MARKER_RE.search(ref["quote"]) and has_alternative_risk(ref, criteria, groups)
                and not classify_alternatives(ref, criteria, groups)
                for ref in refs
            ):
                raise PolicyEvidenceError(
                    "REVIEW_INCOMPLETE",
                    f"补录事项 {issue['issue_id']} 仍须保留原文中的替代条件，不能将替代项冻结为独立必备项",
                )
        if issue["kind"] not in OR_REVIEW_KINDS:
            continue
        scope = resolution["source_refs"] if resolution["action"] == "resolve" else []
        narrowed = bool(scope and scope != refs)
        if narrowed:
            if not _valid_or_scope(refs, scope):
                raise PolicyEvidenceError("REVIEW_INCOMPLETE", f"待核实事项 {issue['issue_id']} 的 OR 分组范围必须保留原文中的选择关系")
            refs = scope
        if issue["kind"] != "missing_or_group" and resolution["action"] == "resolve":
            if refs and all(classify_alternatives(ref, criteria, groups) for ref in refs):
                continue
            raise PolicyEvidenceError(
                "REVIEW_INCOMPLETE",
                f"待核实事项 {issue['issue_id']} 的替代条件须保留在单条判据的定义和证据标准中，或落实到对应 OR 分组",
            )
        affected_ids = {
            criterion["criterion_id"]
            for criterion in criteria
            if any(
                citation["source_id"] == ref["source_id"]
                and citation["start"] < ref["end"] and ref["start"] < citation["end"]
                for citation in criterion["source_refs"]
                for ref in refs
            )
        }
        if resolution["action"] == "exclude":
            if not affected_ids:
                continue
        elif len(affected_ids) == 1:
            single_id = next(iter(affected_ids))
            single_crit = next(c for c in criteria if c["criterion_id"] == single_id)
            if refs and all(_covers_source_ref(ref, single_crit["source_refs"]) for ref in refs):
                continue
        elif len(affected_ids) >= 2 and all(
            any(
                group["operator"] == "or"
                and (not full_policy or compatible_alternative_members(group["criterion_ids"], criteria_by_id))
                and affected_ids.issubset(group["criterion_ids"])
                and (not narrowed or affected_ids == set(group["criterion_ids"]))
                and _covers_source_ref(ref, group["source_refs"])
                for group in groups
            )
            for ref in refs
        ):
            continue
        raise PolicyEvidenceError(
            "REVIEW_INCOMPLETE",
            f"待核实事项 {issue['issue_id']} 须补齐对应的 OR 分组，或排除原条款及其判据",
        )


def _valid_or_scope(original_refs: list[dict[str, Any]], scope: list[dict[str, Any]]) -> bool:
    def contains(original: dict[str, Any], part: dict[str, Any]) -> bool:
        if original["source_id"] != part["source_id"]:
            return False
        start = part["start"] - original["start"]
        end = part["end"] - original["start"]
        quote = original["quote"]
        return (
            0 <= start < end <= len(quote)
            and (start == 0 or quote[:start].rstrip()[-1:] in (",", "，", ";", "；"))
            and (end == len(quote) or quote[end:].lstrip()[:1] in (",", "，", ";", "；"))
        )

    if not all(
        OR_MARKER_RE.search(part["quote"]) and any(contains(original, part) for original in original_refs)
        for part in scope
    ):
        return False
    return all(
        any(
            part["source_id"] == original["source_id"]
            and part["start"] <= original["start"] + marker.start()
            and original["start"] + marker.end() <= part["end"]
            for part in scope
        )
        for original in original_refs
        for marker in OR_MARKER_RE.finditer(original["quote"])
    )


def freeze_policy(
    draft: Mapping[str, Any],
    *,
    review: Mapping[str, Any],
    store: PolicyStore | None = None,
    expected_base_version: int | None = None,
    jd_ir: Mapping[str, Any] | None = None,
    validation: Mapping[str, Any] | None = None,
    review_kind: str | None = None,
) -> dict[str, Any]:
    """校验人工审批记录并生成对应版本的不可变 Policy 快照。

    若提供 ``store``，将在互斥锁与 ``expected_base_version`` 校验下原子落盘。
    """
    from .policy_v2_review import DRAFT_SCHEMA, assemble_v2_snapshot

    if isinstance(draft, Mapping) and draft.get("schema_version") == DRAFT_SCHEMA:
        snapshot = assemble_v2_snapshot(draft, jd_ir, validation, review, review_kind=review_kind,
                                        expected_base_version=expected_base_version)
        if store is not None:
            store.save_frozen_snapshot(snapshot, review, expected_base_version=draft["base_version"], draft=draft,
                                       jd_ir=jd_ir, validation=validation, review_kind=review_kind)
        return snapshot
    valid_draft = validate_policy_draft(draft)
    full_policy = valid_draft["schema_version"] == FULL_POLICY_DRAFT_SCHEMA_VERSION
    valid_review = validate_review_decision(review, valid_draft)

    if expected_base_version is not None and (type(expected_base_version) is not int or expected_base_version < 1):
        raise PolicyEvidenceError("SCHEMA_INVALID", "expected_base_version 必须为 null 或 >= 1 的整数")

    draft_base = valid_draft["base_version"]
    if draft_base is not None:
        if expected_base_version is not None and expected_base_version != draft_base:
            raise PolicyEvidenceError(
                "VERSION_CONFLICT",
                f"请求基线版本 ({expected_base_version}) 与草稿绑定基线 ({draft_base}) 不一致",
                details={"expected_base_version": expected_base_version, "draft_base_version": draft_base},
            )
        effective_base_version: int | None = draft_base
    else:
        if expected_base_version is not None:
            raise PolicyEvidenceError(
                "VERSION_CONFLICT",
                f"初始草稿 (base_version=null) 不能指定非空 expected_base_version={expected_base_version}",
                details={"expected_base_version": expected_base_version, "draft_base_version": None},
            )
        effective_base_version = None

    sources = deepcopy(valid_draft["sources"])
    sources_by_id = {s["source_id"]: s for s in sources}
    draft_crits = {c["criterion_id"]: c for c in valid_draft["proposed_criteria"]}
    draft_groups = {g["group_id"]: g for g in valid_draft["proposed_groups"]}

    approved_criteria: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []

    for dec in valid_review["decisions"]:
        cid = dec["criterion_id"]
        action = dec["action"]
        orig = draft_crits[cid]

        if action == "exclude":
            for ref in orig["source_refs"]:
                exclusions.append({
                    "source_ref": deepcopy(ref),
                    "reason": dec["reason"],
                    "reviewed_by": valid_review["reviewed_by"],
                    "reviewed_at": valid_review["reviewed_at"],
                })
            continue

        if action == "approve":
            candidate = deepcopy(orig)
            candidate["review_status"] = "approved"
        else:
            candidate = deepcopy(dec["revised_criterion"])
            if candidate.get("criterion_id") != cid:
                raise PolicyEvidenceError("SCHEMA_INVALID", f"修订判据的 criterion_id 必须保持为 {cid}")
            candidate["review_status"] = "approved"
            candidate["revision_note"] = dec["reason"]

        validated_c = validate_criterion(
            candidate, sources_by_id, frozen=True, label=f"Criterion({cid})", allow_trait=full_policy,
        )
        approved_criteria.append(validated_c)

    for idx, item in enumerate(valid_review.get("added_criteria", [])):
        candidate = {**item, "review_status": "approved"}
        criterion = validate_criterion(
            candidate, sources_by_id, frozen=True, label=f"ReviewDecision.added_criteria[{idx}]", allow_trait=full_policy,
        )
        if criterion["criterion_id"] in draft_crits:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", "新增判据 ID 已在草稿使用")
        approved_criteria.append(criterion)

    if not approved_criteria:
        raise PolicyEvidenceError("REVIEW_INCOMPLETE", "审批后至少须保留一条已批准的判据，无法冻结空 Policy")

    approved_cids = {c["criterion_id"] for c in approved_criteria}
    approved_groups: list[dict[str, Any]] = []
    excluded_gids: set[str] = set()

    for gdec in valid_review["group_decisions"]:
        gid = gdec["group_id"]
        action = gdec["action"]
        orig_g = draft_groups[gid]

        if action == "exclude":
            excluded_gids.add(gid)
            for ref in orig_g["source_refs"]:
                exclusions.append({
                    "source_ref": deepcopy(ref),
                    "reason": gdec["reason"],
                    "reviewed_by": valid_review["reviewed_by"],
                    "reviewed_at": valid_review["reviewed_at"],
                })
            continue

        candidate_g = deepcopy(orig_g) if action == "approve" else deepcopy(gdec["revised_group"])
        if candidate_g.get("group_id") != gid:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"修订组合的 group_id 必须保持为 {gid}")
        validated_g = validate_criterion_group(
            candidate_g, sources_by_id, approved_cids, frozen=True, label=f"CriterionGroup({gid})",
        )
        approved_groups.append(validated_g)

    for idx, item in enumerate(valid_review.get("added_groups", [])):
        group = validate_criterion_group(
            item, sources_by_id, approved_cids, frozen=True, label=f"ReviewDecision.added_groups[{idx}]",
        )
        if group["group_id"] in draft_groups:
            raise PolicyEvidenceError("SCHEMA_INVALID", "新增分组 ID 已在草稿使用")
        approved_groups.append(group)

    draft_issues = {i["issue_id"]: i for i in valid_draft["issues"]}
    _validate_issue_outcomes(
        draft_issues, valid_review["issue_resolutions"], approved_criteria, approved_groups,
        full_policy=full_policy,
    )
    for ires in valid_review["issue_resolutions"]:
        if ires["action"] == "exclude":
            combined_refs: list[dict[str, Any]] = []
            seen_ref_keys: set[tuple[str, int, int]] = set()
            for ref in (*draft_issues[ires["issue_id"]]["source_refs"], *ires["source_refs"]):
                key = (ref["source_id"], ref["start"], ref["end"])
                if key not in seen_ref_keys:
                    seen_ref_keys.add(key)
                    combined_refs.append(ref)
            for ref in combined_refs:
                exclusions.append({
                    "source_ref": deepcopy(ref),
                    "reason": ires["reason"],
                    "reviewed_by": valid_review["reviewed_by"],
                    "reviewed_at": valid_review["reviewed_at"],
                })

    # 同步判据的 group_id：若原组合被排除，置空；若组合保留，成员判据指向该 group_id
    approved_gids = {g["group_id"] for g in approved_groups}
    member_to_gid: dict[str, str] = {}
    for grp in approved_groups:
        for cid in grp["criterion_ids"]:
            if cid in member_to_gid:
                raise PolicyEvidenceError("UNRESOLVED_GROUP", f"判据 {cid} 同时属于多个冻结组合")
            member_to_gid[cid] = grp["group_id"]

    for crit in approved_criteria:
        if crit["criterion_id"] in member_to_gid:
            crit["group_id"] = member_to_gid[crit["criterion_id"]]
        elif crit["group_id"] in excluded_gids or crit["group_id"] not in approved_gids:
            crit["group_id"] = None

    full_policy_fields: dict[str, Any] = {}
    if full_policy:
        source_clauses = policy_source_clauses(sources)
        for item in (*approved_criteria, *approved_groups):
            for ref in item["source_refs"]:
                if not any(
                    clause["section"] != "background"
                    and clause["start"] <= ref["start"] and ref["end"] <= clause["end"]
                    for clause in source_clauses[ref["source_id"]]
                ):
                    raise PolicyEvidenceError("SOURCE_INVALID", "审批判据或组合引用了背景或已隔离的区间")
        for field in POLICY_BACKGROUND_FIELDS:
            background = valid_review["background_decisions"][field]["background"]
            if background is None:
                full_policy_fields[field] = None
                continue
            text = background["text"]
            if contains_sensitive_text(text):
                raise PolicyEvidenceError("SOURCE_INVALID", f"已审批的 {field} 包含敏感信息")
            for ref in background["source_refs"]:
                if not any(
                    clause["start"] <= ref["start"] and ref["end"] <= clause["end"]
                    for clause in source_clauses[ref["source_id"]]
                ):
                    raise PolicyEvidenceError("SOURCE_INVALID", f"已审批的 {field} 引用了已隔离或非条款区间")
            full_policy_fields[field] = text
        for name in POLICY_INDEX_NAMES:
            full_policy_fields[f"{name}_ids"] = valid_review[f"{name}_review"]["criterion_ids"]

    next_version = (effective_base_version or 0) + 1
    approval_id = generate_opaque_id(
        "APR",
        [valid_draft["draft_id"], valid_review["reviewed_by"], valid_review["reviewed_at"], next_version],
    )
    snapshot: dict[str, Any] = {
        "schema_version": FULL_POLICY_SCHEMA_VERSION if full_policy else POLICY_SCHEMA_VERSION,
        "policy_id": valid_draft["policy_id"],
        "version": next_version,
        "role_id": valid_draft["role_id"],
        "role_name": valid_draft["role_name"],
        "profile_id": valid_draft["profile_id"],
        "department": valid_draft["department"],
        "state": "frozen",
        "sources": sources,
        "criteria": approved_criteria,
        "groups": approved_groups,
        "exclusions": exclusions,
        "approval": {
            "approval_id": approval_id,
            "reviewed_by": valid_review["reviewed_by"],
            "reviewed_at": valid_review["reviewed_at"],
            "draft_sha256": valid_draft["draft_sha256"],
        },
        "build_provenance": deepcopy(valid_draft["build_provenance"]),
        "snapshot_sha256": "",
        **full_policy_fields,
    }
    snapshot["snapshot_sha256"] = compute_snapshot_hash(snapshot)
    validated = validate_policy_snapshot(snapshot, verify_hash=True)

    if store is not None:
        if full_policy:
            store.save_frozen_snapshot(
                validated, valid_review, expected_base_version=effective_base_version, draft=valid_draft,
            )
        else:
            store.save_frozen_snapshot(validated, valid_review, expected_base_version=effective_base_version)
    return validated


def load_policy_snapshot(
    store_or_path: PolicyStore | str | Path,
    *,
    policy_id: str | None = None,
    version: int | None = None,
    expected_sha256: str | None = None,
    allow_policy_v2: bool = True,
) -> dict[str, Any]:
    """只读加载并强制重验冻结 Policy 快照（支持 Store 或单文件路径）。"""
    if isinstance(store_or_path, (str, Path)):
        path = Path(store_or_path)
        if not path.exists():
            raise FileNotFoundError(f"Policy 快照文件不存在: {path}")
        parsed = parse_strict_json(path.read_bytes())
        snap = validate_policy_snapshot(parsed, verify_hash=True, allow_policy_v2=allow_policy_v2)
        if policy_id is not None and snap["policy_id"] != policy_id:
            raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "快照 policy_id 与预期不一致")
        if version is not None and snap["version"] != version:
            raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "快照 version 与预期不一致")
        if expected_sha256 is not None and snap["snapshot_sha256"] != expected_sha256:
            raise PolicyEvidenceError("POLICY_HASH_MISMATCH", "快照 snapshot_sha256 与预期不一致")
        return snap

    if policy_id is None or version is None:
        raise PolicyEvidenceError("SCHEMA_INVALID", "从 PolicyStore 加载快照时必须显式指定 policy_id 和 version")
    snap = store_or_path.load_snapshot(policy_id, version=version, expected_sha256=expected_sha256)
    if not allow_policy_v2 and snap.get("schema_version") == POLICY_V2_SCHEMA_VERSION:
        raise PolicyEvidenceError("SCHEMA_INVALID", "此入口尚不支持 Policy 2.0")
    return snap
