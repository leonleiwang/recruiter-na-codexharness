#!/usr/bin/env python3
"""Convert inspection_technician_v1.json into Policy 2.0 frozen snapshots."""
from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from match.policy_evidence import LocalJsonPolicyStore, RunConfig, freeze_policy
from match.policy_evidence.jd_ir import JD_IR_TASK
from match.policy_evidence.policy_v2 import validate_policy_v2_snapshot
from match.policy_evidence.policy_v2_builder import POLICY_V2_BUILDER_TASK, build_policy_v2_draft
from match.policy_evidence.policy_v2_review import build_v2_review_template

V1_POLICY_PATH = ROOT / "knowledge" / "recruiting" / "policies" / "inspection_technician_v1.json"
STORE_ROOT = ROOT / "knowledge" / "recruiting" / "policies" / "store"
REVIEWED_BY = "Yushilong_allprocess_v2.3"
REVIEWED_AT = "2026-09-11T00:00:00Z"


def _qualifiers() -> dict[str, Any]:
    return {
        "numbers": [],
        "domains": [],
        "tools": [],
        "methods": [],
        "degree": None,
        "scope": None,
        "other": [],
    }


def _dimension_from_key(key: str) -> str:
    return {
        "capabilities": "capability",
        "experiences": "experience",
        "traits": "trait",
    }[key]


def _verification_methods(decision_mode: str) -> list[str]:
    if decision_mode == "interview_verify":
        return ["interview"]
    return ["resume"]


def _build_role_spec(v1: dict[str, Any], *, policy_id: str, role_id: str, profile_id: str, role_name: str) -> dict[str, Any]:
    overrides = (v1.get("profile_criterion_overrides") or {}).get(profile_id) or {}
    hard_overrides = (v1.get("profile_hard_filter_overrides") or {}).get(profile_id) or {}
    hard_filters = deepcopy(v1.get("hard_filters") or {})
    hard_filters.update(deepcopy(hard_overrides))

    items: list[dict[str, Any]] = []
    # 1. Hard filters (education, certification, location)
    items.append({
        "name": "学历要求",
        "definition": hard_filters["education"],
        "dimension": "qualification",
        "clause_type": "requirement",
        "explicit_level": "must",
        "requirement_kind": "education",
        "explicit_hard": True,
        "verification_methods": ["resume"],
        "required_facts": [hard_filters["education"]],
        "partial_rule": "简历提及学历或专业方向但未写明完整信息，需人工核实。",
        "contradiction_rule": "仅当简历明确写出不符合大专及以上或明显不相关专业时才构成反证；未提及不构成反证。",
        "clause_text": f"学历硬性要求：{hard_filters['education']}",
    })
    items.append({
        "name": "检验资格证",
        "definition": hard_filters["certification"],
        "dimension": "qualification",
        "clause_type": "requirement",
        "explicit_level": "must",
        "requirement_kind": "other",
        "explicit_hard": True,
        "verification_methods": ["resume"],
        "required_facts": [hard_filters["certification"]],
        "partial_rule": "简历提及相关医学检验学习或报考意向，但未明确持证或报名状态，需人工核实。",
        "contradiction_rule": "仅当简历明确写出资格证已过期、暂停、吊销或明确无报考/持证条件时才构成反证；未提及不构成反证。",
        "clause_text": f"资格证硬性要求：{hard_filters['certification']}",
    })
    items.append({
        "name": "工作地点",
        "definition": f"工作地点：{hard_filters['location']}",
        "dimension": "other",
        "clause_type": "requirement",
        "explicit_level": "must",
        "requirement_kind": "other",
        "explicit_hard": True,
        "verification_methods": ["resume"],
        "required_facts": [f"候选人现居地、期望工作城市为{hard_filters['location']}或明确接受{hard_filters['location']}工作"],
        "partial_rule": "简历未写明当前城市或期望城市，或仅提及周边城市但未拒绝目标地点，需确认到岗意愿。",
        "contradiction_rule": f"仅当简历明确表示不接受在{hard_filters['location']}工作时才构成反证；异地或未提及不构成反证。",
        "clause_text": f"工作地点硬性要求：接受在{hard_filters['location']}工作",
    })

    # 2. Red lines
    for idx, red in enumerate(hard_filters.get("red_lines") or [], 1):
        items.append({
            "name": f"红线{idx}",
            "definition": red,
            "dimension": "qualification",
            "clause_type": "prohibition",
            "explicit_level": "must",
            "requirement_kind": "prohibition",
            "explicit_hard": False,
            "verification_methods": ["resume"],
            "required_facts": [f"简历存在明确事实表明：{red}"],
            "partial_rule": "简历存在相关线索但无法确认是否属于禁止情形，需人工核实。",
            "contradiction_rule": "仅当简历明确证明不存在该禁止情形时构成反证；未提及不构成反证。",
            "clause_text": f"禁止情形：{red}",
        })

    # 3. Capabilities, experiences, traits
    for section_key in ("capabilities", "experiences", "traits"):
        dimension = _dimension_from_key(section_key)
        for row in v1.get(section_key) or []:
            name = str(row["name"])
            patch = overrides.get(name)
            if isinstance(patch, dict) and patch.get("applicable") is False:
                continue
            merged = deepcopy(row)
            if isinstance(patch, dict):
                merged.update({k: v for k, v in patch.items() if k != "applicable"})
            level_zh = str(merged.get("level") or "必须")
            explicit_level = "preferred" if level_zh == "优先" else "must"
            clause_type = "preference" if explicit_level == "preferred" else "requirement"
            is_exp = section_key == "experiences"
            req_kind = "work_experience" if is_exp else "other"
            explicit_hard = bool(is_exp and explicit_level == "must")
            desc = str(merged.get("description") or name)
            hints = str(merged.get("evidence_hints") or desc)
            items.append({
                "name": name,
                "definition": desc,
                "dimension": dimension,
                "clause_type": clause_type,
                "explicit_level": explicit_level,
                "requirement_kind": req_kind,
                "explicit_hard": explicit_hard,
                "verification_methods": ["interview"] if section_key == "traits" else _verification_methods(str(merged.get("decision_mode") or "resume_evidence")),
                "required_facts": [desc, f"取证线索：{hints}"],
                "partial_rule": "简历出现部分相关经历或线索，但范围、时长或独立承担程度未完全满足要求，需进一步核实。",
                "contradiction_rule": "仅当简历存在明确相反事实时构成反证；未提及不构成反证。",
                "clause_text": f"{name}（{level_zh}）：{desc}",
            })

    return {
        "policy_id": policy_id,
        "role_id": role_id,
        "profile_id": profile_id,
        "role_name": role_name,
        "department": str(v1.get("department") or ""),
        "description": str(v1.get("description") or ""),
        "business_challenge": list(v1.get("biz_challenge") or []),
        "items": items,
    }


class _DeterministicPolicyModel:
    uses_network = False
    model_id = "deterministic-v1-migrator"
    model_version = "1.0"

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.requests: list[str] = []

    def generate(self, task: str, payload: dict[str, Any], schema: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        self.requests.append(task)
        if task == JD_IR_TASK:
            return self._ir_response(payload)
        if task == POLICY_V2_BUILDER_TASK:
            return self._draft_response(payload)
        raise RuntimeError(f"Unexpected task: {task}")

    def _group_clauses(self, clauses: list[dict[str, Any]]) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]], list[list[dict[str, Any]]]]:
        jd_sid = clauses[0]["source_id"]
        jd_clauses = [c for c in clauses if c["source_id"] == jd_sid]
        prof_clauses = [c for c in clauses if c["source_id"] != jd_sid]

        cursor = 0
        item_groups: list[list[dict[str, Any]]] = []
        for item in self.spec["items"]:
            matched: list[dict[str, Any]] = []
            while cursor < len(jd_clauses) and jd_clauses[cursor]["text"] in item["clause_text"]:
                matched.append(jd_clauses[cursor])
                cursor += 1
            if not matched:
                raise RuntimeError(f"Failed to align JD clauses for item: {item['name']}")
            item_groups.append(matched)

        p_cursor = 0
        desc_group: list[dict[str, Any]] = []
        while p_cursor < len(prof_clauses) and prof_clauses[p_cursor]["text"] in self.spec["description"]:
            desc_group.append(prof_clauses[p_cursor])
            p_cursor += 1
        chal_groups: list[list[dict[str, Any]]] = []
        for chal in self.spec["business_challenge"]:
            matched = []
            while p_cursor < len(prof_clauses) and prof_clauses[p_cursor]["text"] in chal:
                matched.append(prof_clauses[p_cursor])
                p_cursor += 1
            chal_groups.append(matched)
        return item_groups, desc_group, chal_groups

    def _ir_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        item_groups, desc_group, chal_groups = self._group_clauses(payload["clauses"])

        requirements: list[dict[str, Any]] = []
        coverage: list[dict[str, Any]] = []

        for idx, (item, group) in enumerate(zip(self.spec["items"], item_groups)):
            ref = f"req_{idx}"
            quotes = [{"clause_id": c["clause_id"], "quote": c["text"]} for c in group]
            requirements.append({
                "ref": ref,
                "clause_type": item["clause_type"],
                "subject": None,
                "predicate": None,
                "object": None,
                "qualifiers": _qualifiers(),
                "explicit_level": item["explicit_level"],
                "conditions": [],
                "polarity": "negative" if item["clause_type"] == "prohibition" else "affirmative",
                "source_quotes": quotes,
                "residual_information": [],
            })
            for c in group:
                coverage.append({
                    "clause_id": c["clause_id"],
                    "disposition": "requirement",
                    "member_refs": [ref],
                    "reason": "由 v1 核验政策条款映射",
                })

        # Background clauses (description + business_challenge)
        requirements.append({
            "ref": "bg_desc",
            "clause_type": "background",
            "subject": None,
            "predicate": None,
            "object": None,
            "qualifiers": _qualifiers(),
            "explicit_level": None,
            "conditions": [],
            "polarity": "affirmative",
            "source_quotes": [{"clause_id": c["clause_id"], "quote": c["text"]} for c in desc_group],
            "residual_information": [],
        })
        for c in desc_group:
            coverage.append({
                "clause_id": c["clause_id"],
                "disposition": "background",
                "member_refs": ["bg_desc"],
                "reason": "岗位概述",
            })
        for idx, group in enumerate(chal_groups):
            ref = f"bg_chal_{idx}"
            requirements.append({
                "ref": ref,
                "clause_type": "background",
                "subject": None,
                "predicate": None,
                "object": None,
                "qualifiers": _qualifiers(),
                "explicit_level": None,
                "conditions": [],
                "polarity": "affirmative",
                "source_quotes": [{"clause_id": c["clause_id"], "quote": c["text"]} for c in group],
                "residual_information": [],
            })
            for c in group:
                coverage.append({
                    "clause_id": c["clause_id"],
                    "disposition": "background",
                    "member_refs": [ref],
                    "reason": "岗位业务挑战",
                })

        return {
            "requirements": requirements,
            "logic_groups": [],
            "coverage": coverage,
            "issues": [],
        }

    def _draft_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        item_groups, desc_group, chal_groups = self._group_clauses(payload["sources"]["clauses"])
        ir_reqs = payload["jd_ir"]["requirements"]
        n_items = len(self.spec["items"])

        criteria: list[dict[str, Any]] = []
        for idx, (item, group, unit) in enumerate(zip(self.spec["items"], item_groups, ir_reqs[:n_items])):
            criteria.append({
                "ref": f"c_{idx}",
                "requirement_ids": [unit["requirement_id"]],
                "name": item["name"],
                "definition": item["definition"],
                "dimension": item["dimension"],
                "verification_methods": item["verification_methods"],
                "evidence_standard": {
                    "required_facts": item["required_facts"],
                    "partial_rule": item["partial_rule"],
                    "contradiction_rule": item["contradiction_rule"],
                },
                "source_quotes": [{"clause_id": c["clause_id"], "quote": c["text"]} for c in group],
                "requirement_kind": item["requirement_kind"],
                "explicit_hard": item["explicit_hard"],
                "allows_exception": False,
            })

        desc_unit = ir_reqs[n_items]
        chal_units = ir_reqs[n_items + 1 :]
        background = [{
            "field": "description",
            "requirement_ids": [desc_unit["requirement_id"]],
            "text": self.spec["description"],
            "source_quotes": [{"clause_id": c["clause_id"], "quote": c["text"]} for c in desc_group],
        }]
        for text, group, unit in zip(self.spec["business_challenge"], chal_groups, chal_units):
            background.append({
                "field": "business_challenge",
                "requirement_ids": [unit["requirement_id"]],
                "text": text,
                "source_quotes": [{"clause_id": c["clause_id"], "quote": c["text"]} for c in group],
            })

        return {
            "criteria": criteria,
            "background": background,
            "exclusions": [],
            "issues": [],
        }


def migrate_all(store_root: Path = STORE_ROOT) -> list[dict[str, Any]]:
    v1 = json.loads(V1_POLICY_PATH.read_text(encoding="utf-8"))
    store = LocalJsonPolicyStore(store_root)
    targets = [
        ("POL-INSPECTION-FRESH", "ROLE-INSPECTION-FRESH", "PROFILE-91603AA55F6E", "检验技术员（应届）"),
        ("POL-INSPECTION-EXP", "ROLE-INSPECTION-EXP", "PROFILE-412167F2937C", "检验技术员（社招）"),
    ]
    frozen_list: list[dict[str, Any]] = []
    for policy_id, role_id, profile_id, role_name in targets:
        if store.list_versions(policy_id):
            snap = store.load_snapshot(policy_id)
            frozen_list.append(snap)
            continue
        spec = _build_role_spec(
            v1,
            policy_id=policy_id,
            role_id=role_id,
            profile_id=profile_id,
            role_name=role_name,
        )
        jd_text = "\n".join(item["clause_text"] for item in spec["items"])
        profile_text = "\n".join([spec["description"], *spec["business_challenge"]])
        model = _DeterministicPolicyModel(spec)
        cfg = RunConfig(
            provider_id="offline",
            model_id="deterministic-v1-migrator",
            model_version="1.0",
            max_input_chars=60000,
        )
        built = build_policy_v2_draft(
            jd_text,
            profile_text,
            role_id=role_id,
            policy_id=policy_id,
            role_name=role_name,
            profile_id=profile_id,
            department=spec["department"],
            model=model,
            config=cfg,
        )
        review = build_v2_review_template(
            built["draft"],
            jd_ir=built["jd_ir"],
            validation=built["validation"],
            review_kind="business_approval",
        )
        review["confirmed"] = True
        review["confirm_all"] = True
        review["reviewed_by"] = REVIEWED_BY
        review["reviewed_at"] = REVIEWED_AT
        review["business_authorization_ref"] = "RECRUITER_V2.3_ACCEPTED"
        for res in review.get("issue_resolutions") or []:
            res["action"] = "resolve"
            res["reason"] = "按 v1 已核验业务基线确认口径"
        snap = freeze_policy(
            built["draft"],
            review=review,
            jd_ir=built["jd_ir"],
            validation=built["validation"],
            review_kind="business_approval",
            store=store,
        )
        validate_policy_v2_snapshot(snap, verify_hash=True, jd_ir=built["jd_ir"])
        frozen_list.append(snap)
    return frozen_list


if __name__ == "__main__":
    snapshots = migrate_all()
    for snap in snapshots:
        print(
            f"Migrated {snap['policy_id']} v{snap['version']} "
            f"(criteria={len(snap['criteria'])}, hard={len(snap['hard_filter_ids'])}, "
            f"red={len(snap['red_line_ids'])}, sha256={snap['snapshot_sha256'][:12]}...)"
        )
