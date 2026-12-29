"""Request-scoped temporary Policy 2.0 generation, adjustment, and review export.

Temporary policies NEVER mutate ``knowledge/recruiting/policies/store/`` or
``registry.json``. They are attached strictly to the owning request's JSON
payload. Only confirmed snapshots are eligible for screening.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
import re
from pathlib import Path
from typing import Any

_SENSITIVE_CRITERION_RE = re.compile(
    r"籍贯|生源地|怀孕|备孕|育有|婚后|仅需[男女]|要求[男女]|[男女]员工|^[男女]$|"
    r"(?:\d{1,3}|[一二三四五六七八九十百两]+)(?:周)?岁|"
    r"仅限男|仅限女|限男|限女|男性优先|女性优先|男性|女性|性别|男女|年龄|岁以下|岁以上|周岁|"
    r"婚育|婚姻|婚史|婚否|已婚|未婚|离异|丧偶|生育|已育|未育|有无子女|"
    r"民族|宗教|户籍|户口|身高|体重|血型|"
    r"(?:只|仅|限|优先)(?:招收?|招聘|聘用?|接受|考虑|录用|要)?[男女](?:生|士|性)?|"
    r"[男女](?:生|士)?(?:优先|为佳|不限|限定)|[男女]士|[男女]生(?!产|物)|"
    r"\d{1,2}岁(?:以内|之内|起|及以下|及以上|以下|以上|左右|$)|"
    r"身体健康|健康状况|健康证明|无传染病|乙肝|体检合格|犯罪记录"
)

from match.policy_evidence.config import RunConfig
from match.policy_evidence.contracts import (
    POLICY_V2_SCHEMA_VERSION,
    compute_snapshot_hash,
    generate_opaque_id,
    sha256_text,
)
from match.policy_evidence.policy_v2 import resolve_policy_v2_rule
from match.policy_evidence.policy_v2_builder import build_policy_v2_draft

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EXPORT_ROOT = ROOT / "workspace" / "policy_review_queue"


def _is_sensitive_criterion(name: str, definition: str) -> bool:
    return any(_SENSITIVE_CRITERION_RE.search(re.sub(r"\s+", "", value))
               for value in (name, definition))


def pending_temp_policy(snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot.get("state") == "draft" and not snapshot.get("approval") and snapshot.get("snapshot_sha256") == compute_snapshot_hash(snapshot):
        return snapshot
    pending = copy.deepcopy(snapshot)
    pending["state"] = "draft"
    pending.pop("approval", None)
    for criterion in pending.get("criteria") or []:
        criterion["review_status"] = "pending"
    pending["snapshot_sha256"] = compute_snapshot_hash(pending)
    return pending


def confirm_temp_policy(snapshot: dict[str, Any], owner: str) -> dict[str, Any]:
    if contains_sensitive_criteria(snapshot) or snapshot.get("state") != "draft":
        raise ValueError("TEMP_POLICY_BLOCKED")
    approved = copy.deepcopy(snapshot)
    approved["state"] = "frozen"
    for criterion in approved.get("criteria") or []:
        criterion["review_status"] = "approved"
    approved["approval"] = {
        "approval_id": generate_opaque_id("APR", ["TMP", snapshot["snapshot_sha256"]]),
        "reviewed_by": f"session_temp:{owner}",
        "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "review_kind": "business_approval",
        "draft_sha256": snapshot["snapshot_sha256"],
    }
    approved["snapshot_sha256"] = compute_snapshot_hash(approved)
    return approved


def contains_sensitive_criteria(snapshot: dict[str, Any]) -> bool:
    for criterion in snapshot.get("criteria") or []:
        name = str(criterion.get("name") or "")
        evidence = criterion.get("evidence_standard") or {}
        if _is_sensitive_criterion(name, str(criterion.get("definition") or "")):
            return True
        if any(_is_sensitive_criterion(name, str(fact)) for fact in evidence.get("required_facts") or []):
            return True
    return False


def sanitize_policy_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return hiring-manager-safe plain-language summary of a Policy snapshot."""
    criteria = snapshot.get("criteria") or []
    hard_ids = set(snapshot.get("hard_filter_ids") or [])
    red_ids = set(snapshot.get("red_line_ids") or [])
    hard_items: list[str] = []
    focus_items: list[str] = []
    bonus_items: list[str] = []
    for c in criteria:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("criterion_id") or "")
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        level = str(c.get("level") or "must")
        if cid in hard_ids or cid in red_ids:
            hard_items.append(name)
        elif level == "preferred":
            bonus_items.append(name)
        else:
            focus_items.append(name)
    return {
        "hard_requirements": hard_items,
        "evaluation_focus": focus_items[:10],
        "bonus_items": bonus_items[:10],
        "total_criteria_count": len(criteria),
    }


def _unwrap_single_model(model: Any) -> Any:
    """build_policy_v2_draft requires max_requests_per_generate == 1."""
    if getattr(model, "max_requests_per_generate", 1) == 1:
        return model
    models = getattr(model, "_models", None)
    if isinstance(models, list) and models:
        return models[0]
    return model


def _ensure_human_amendment_source(sources: list[dict[str, Any]], content: str) -> dict[str, Any]:
    """Append a valid human_amendment source document and return a source_ref pointing at it."""
    text = str(content or "").strip() or "HR 会话补充要求"
    source_id = generate_opaque_id("SRC", ["HUMAN-AMEND", text])
    existing = next((s for s in sources if isinstance(s, dict) and s.get("source_id") == source_id), None)
    content_hash = sha256_text(text)
    if existing is None:
        sources.append({
            "source_id": source_id,
            "kind": "human_amendment",
            "content": text,
            "content_sha256": content_hash,
            "source_path": "inline:hr_session_amendment",
        })
    return {
        "source_id": source_id,
        "source_hash": content_hash,
        "start": 0,
        "end": len(text),
        "quote": text,
    }


def _set_basis_rule(
    basis: dict[str, Any],
    *,
    requirement_kind: str,
    explicit_level: str | None,
    explicit_hard: bool,
    allows_exception: bool,
) -> dict[str, Any]:
    rule = resolve_policy_v2_rule(
        requirement_kind=requirement_kind,
        explicit_level=explicit_level,
        explicit_hard=explicit_hard,
        allows_exception=allows_exception,
    )
    basis["requirement_kind"] = requirement_kind
    basis["explicit_level"] = explicit_level
    basis["explicit_hard"] = explicit_hard
    basis["allows_exception"] = allows_exception
    basis["basis"] = rule["basis"]
    basis["prohibition_ref"] = None
    basis["prohibited_fact"] = None
    return rule


def build_temp_policy_from_jd(
    jd_text: str,
    *,
    position_title: str,
    owner_staff_id: str,
    model: Any,
) -> dict[str, Any]:
    """Compile a plain JD string into a runnable request-scoped Policy 2.0 snapshot."""
    text = str(jd_text or "").strip()
    if not text:
        raise ValueError("JD_TEXT_REQUIRED")
    title = str(position_title or "未命名岗位").strip()
    single = _unwrap_single_model(model)
    uses_network = bool(getattr(single, "uses_network", False))
    role_id = generate_opaque_id("ROLE", ["TMP", title])
    policy_id = generate_opaque_id("POL", ["TMP", title, text])
    cfg = RunConfig(
        provider_id=str(getattr(single, "provider_id", "offline") or "offline"),
        model_id=str(getattr(single, "model_id", "offline") or "offline"),
        model_version=getattr(single, "model_version", None),
        network_authorized=uses_network,
        text_authorized=True,
        timeout_seconds=70.0,
    )
    built = build_policy_v2_draft(
        text,
        role_id=role_id,
        role_name=title,
        policy_id=policy_id,
        model=single,
        config=cfg,
    )
    draft = built["draft"]

    import os

    reviewer_enabled = (os.environ.get("RECRUITER_POLICY_REVIEWER_ENABLED") or "true").strip().lower() not in {
        "false", "0", "off", "no",
    }
    semantic_review: dict[str, Any] | None = None
    if (
        reviewer_enabled
        and callable(getattr(single, "generate", None))
        and isinstance(built.get("jd_ir"), dict)
        and isinstance(built.get("validation"), dict)
    ):
        from rn.policy_reviewer import run_review_and_controlled_repair

        semantic_review = run_review_and_controlled_repair(
            draft,
            built["jd_ir"],
            built["validation"],
            model=single,
            owner_staff_id=owner_staff_id,
        )
        if isinstance(semantic_review, dict):
            draft = semantic_review.get("final_draft") or draft

    description = draft.get("proposed_description")
    snapshot: dict[str, Any] = {
        "schema_version": POLICY_V2_SCHEMA_VERSION,
        "policy_id": draft["policy_id"],
        "role_id": draft["role_id"],
        "role_name": draft["role_name"],
        "profile_id": draft.get("profile_id"),
        "department": draft.get("department"),
        "sources": draft["sources"],
        "evidence_guidelines_ref": draft["evidence_guidelines_ref"],
        "version": 1,
        "state": "draft",
        "description": description["text"] if isinstance(description, dict) else None,
        "business_challenge": [
            row["text"] for row in (draft.get("proposed_business_challenge") or []) if isinstance(row, dict)
        ],
        "criteria": [
            {**row, "review_status": "pending"}
            for row in (draft.get("proposed_criteria") or [])
            if isinstance(row, dict)
        ],
        "groups": list(draft.get("proposed_groups") or []),
        "hard_filter_ids": list(draft.get("proposed_hard_filter_ids") or []),
        "red_line_ids": list(draft.get("proposed_red_line_ids") or []),
        "exclusions": [],
        "build_provenance": {
            k: v for k, v in (draft.get("build_provenance") or {}).items()
            if k not in {"group_basis", "revision_history"}
        },
    }
    snapshot["snapshot_sha256"] = compute_snapshot_hash(snapshot)
    result: dict[str, Any] = {
        "snapshot": snapshot,
        "issues": list(draft.get("issues") or []),
        "summary": sanitize_policy_summary(snapshot),
    }
    if isinstance(semantic_review, dict):
        result["semantic_review"] = {
            "outcome": semantic_review.get("outcome"),
            "repair_rounds": semantic_review.get("repair_rounds", 0),
            "repaired_count": len(semantic_review.get("diff") or []),
            "summary_text": str(semantic_review.get("summary_text") or "").strip(),
            "remaining_issues": list(semantic_review.get("remaining_issues") or []),
        }
    return result


def _find_criterion(criteria: list[dict[str, Any]], target: str) -> dict[str, Any] | None:
    q = str(target or "").strip().casefold()
    if not q:
        return None
    for c in criteria:
        if str(c.get("criterion_id") or "").casefold() == q or str(c.get("name") or "").strip().casefold() == q:
            return c
    for c in criteria:
        name = str(c.get("name") or "").strip().casefold()
        if q in name or (name and name in q):
            return c
    return None


def adjust_temp_policy_snapshot(
    snapshot: dict[str, Any],
    operations: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Apply deterministic HR adjustments while keeping Policy 2.0 provenance valid."""
    updated = copy.deepcopy(snapshot)
    sources: list[dict[str, Any]] = list(updated.get("sources") or [])
    criteria: list[dict[str, Any]] = list(updated.get("criteria") or [])
    hard_ids = [str(x) for x in (updated.get("hard_filter_ids") or [])]
    red_ids = [str(x) for x in (updated.get("red_line_ids") or [])]
    groups: list[dict[str, Any]] = list(updated.get("groups") or [])
    provenance = updated.get("build_provenance")
    has_bases = isinstance(provenance, dict) and isinstance(provenance.get("criterion_basis"), list)
    basis_by_id: dict[str, dict[str, Any]] = {}
    if has_bases:
        basis_by_id = {
            str(b["criterion_id"]): b
            for b in provenance["criterion_basis"]
            if isinstance(b, dict) and b.get("criterion_id")
        }
    is_temp_or_draft = (
        snapshot.get("state") == "draft"
        or str((snapshot.get("approval") or {}).get("reviewed_by", "")).startswith("session_temp:")
    )
    notes: list[str] = []

    for op_item in operations or []:
        if not isinstance(op_item, dict):
            continue
        op = str(op_item.get("op") or "").strip().lower()
        target_name = str(op_item.get("criterion") or op_item.get("name") or "").strip()
        if op == "add":
            if not target_name:
                continue
            level_raw = str(op_item.get("level") or "must").strip().lower()
            is_hard = level_raw == "hard"
            is_bonus = level_raw == "bonus"
            definition = str(op_item.get("definition") or target_name).strip()
            if _is_sensitive_criterion(target_name, definition):
                notes.append(f"已拒绝添加敏感/合规禁止条件：{target_name}")
                continue
            cid = generate_opaque_id("CRT", ["TMP-ADD", target_name, definition, level_raw])
            if any(str(c.get("criterion_id")) == cid for c in criteria):
                notes.append(f"判据已存在：{target_name}")
                continue
            source_ref = _ensure_human_amendment_source(sources, definition)
            criteria.append({
                "criterion_id": cid,
                "name": target_name,
                "definition": definition,
                "dimension": "experience",
                "level": "preferred" if is_bonus else "must",
                "verification_methods": ["resume", "interview"],
                "evidence_standard": {
                    "required_facts": [definition],
                    "partial_rule": f"简历体现与「{target_name}」相关的部分经历或线索，但证据不够完整。",
                    "contradiction_rule": f"简历明确显示不具备「{target_name}」所要求的条件。",
                },
                "source_refs": [source_ref],
                "group_id": None,
                "external_capability_id": None,
                "review_status": "pending" if is_temp_or_draft else "approved",
                "revision_note": "HR 会话新增临时判据",
            })
            if has_bases:
                basis_row: dict[str, Any] = {
                    "criterion_id": cid,
                    "requirement_ids": [],
                    "prohibition_ref": None,
                    "prohibited_fact": None,
                }
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level="preferred" if is_bonus else "must",
                    explicit_hard=is_hard,
                    allows_exception=False,
                )
                basis_by_id[cid] = basis_row
            if is_hard and cid not in hard_ids:
                hard_ids.append(cid)
            label = "硬门槛" if is_hard else ("加分项" if is_bonus else "重点评估项")
            notes.append(f"新增{label}：{target_name}")
            continue

        crit = _find_criterion(criteria, target_name)
        if crit is None:
            notes.append(f"未找到判据：{target_name}")
            continue
        cid = str(crit["criterion_id"])
        cname = str(crit.get("name") or cid)
        basis_row = basis_by_id.get(cid)
        if op == "set_hard":
            if _is_sensitive_criterion(cname, str(crit.get("definition") or "")):
                notes.append(f"已拒绝将敏感/合规禁止条件设为硬门槛：{cname}")
                continue
            crit["level"] = "must"
            if cid not in hard_ids:
                hard_ids.append(cid)
            red_ids = [x for x in red_ids if x != cid]
            if basis_row is not None:
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level="must",
                    explicit_hard=True,
                    allows_exception=False,
                )
            notes.append(f"设为硬门槛：{cname}")
        elif op == "set_focus":
            crit["level"] = "must"
            hard_ids = [x for x in hard_ids if x != cid]
            red_ids = [x for x in red_ids if x != cid]
            if basis_row is not None:
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level="must",
                    explicit_hard=False,
                    allows_exception=False,
                )
            notes.append(f"设为重点评估项：{cname}")
        elif op == "set_bonus":
            crit["level"] = "preferred"
            hard_ids = [x for x in hard_ids if x != cid]
            red_ids = [x for x in red_ids if x != cid]
            if basis_row is not None:
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level="preferred",
                    explicit_hard=False,
                    allows_exception=False,
                )
            notes.append(f"设为加分项：{cname}")
        elif op == "remove":
            criteria = [c for c in criteria if str(c.get("criterion_id")) != cid]
            hard_ids = [x for x in hard_ids if x != cid]
            red_ids = [x for x in red_ids if x != cid]
            basis_by_id.pop(cid, None)
            new_groups = []
            dissolved_cids: set[str] = set()
            for g in groups:
                members = [m for m in (g.get("criterion_ids") or []) if m != cid]
                if len(members) >= 2:
                    g["criterion_ids"] = members
                    new_groups.append(g)
                else:
                    dissolved_cids.update(members)
            if dissolved_cids:
                for c in criteria:
                    if str(c.get("criterion_id")) in dissolved_cids:
                        c["group_id"] = None
            groups = new_groups
            notes.append(f"已移除：{cname}")

    updated["sources"] = sources
    updated["criteria"] = criteria
    updated["hard_filter_ids"] = hard_ids
    updated["red_line_ids"] = red_ids
    updated["groups"] = groups
    if has_bases:
        provenance["criterion_basis"] = [basis_by_id[str(c["criterion_id"])] for c in criteria if str(c["criterion_id"]) in basis_by_id]
    if all(updated.get(key, []) == snapshot.get(key, []) for key in (
        "sources", "criteria", "hard_filter_ids", "red_line_ids", "groups", "build_provenance",
    )):
        return snapshot, notes
    if snapshot.get("state") == "draft" or str(
        (snapshot.get("approval") or {}).get("reviewed_by", "")
    ).startswith("session_temp:"):
        return pending_temp_policy(updated), notes
    updated["snapshot_sha256"] = compute_snapshot_hash(updated)
    return updated, notes


def export_temp_policy(
    snapshot: dict[str, Any],
    *,
    request_id: str,
    owner_staff_id: str,
    jd_text: str = "",
    export_root: str | Path | None = None,
) -> dict[str, Any]:
    """Export a temporary Policy package for formal HR review (never freezes it)."""
    root = Path(export_root) if export_root is not None else DEFAULT_EXPORT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    policy_id = str(snapshot.get("policy_id") or "POL-TMP")
    safe_req = "".join(ch for ch in str(request_id or "REQ") if ch.isalnum() or ch in "-_")
    out_path = root / f"{policy_id}-{safe_req}.json"
    package = {
        "schema_version": "rn-policy-review-export/1.0",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "exported_by": str(owner_staff_id or ""),
        "request_id": str(request_id or ""),
        "status": "PENDING_FORMAL_REVIEW",
        "position_title": str(snapshot.get("role_name") or ""),
        "jd_text": str(jd_text or ""),
        "policy_snapshot": snapshot,
    }
    out_path.write_text(json.dumps(package, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "export_path": str(out_path),
        "policy_id": policy_id,
        "snapshot_sha256": str(snapshot.get("snapshot_sha256") or ""),
    }
