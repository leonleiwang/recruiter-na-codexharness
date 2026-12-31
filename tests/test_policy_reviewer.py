"""Offline unit & integration tests for lightweight Policy Reviewer + 1-round controlled auto-repair."""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime"))

from match.policy_evidence.contracts import (
    compute_draft_hash,
    generate_opaque_id,
    parse_strict_json,
    sha256_json,
    utc_now_rfc3339,
)
from rn.notable_sync import POLICY_SHEET_NAME, PolicyNotableSyncEngine
from rn.policy_lifecycle import PolicyLifecycleService
from rn.policy_reviewer import apply_controlled_patch, run_review_and_controlled_repair
from rn.resume_screening.decision.policy_registry import PolicyRegistry

_REAL_STORE = ROOT / "knowledge" / "recruiting" / "policies" / "store"


def _load_clean_bundle(policy_id: str = "POL-HRSSC-SPEC") -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    ver = parse_strict_json((_REAL_STORE / policy_id / "versions" / "0001.json").read_bytes())
    approval_id = ver["approval"]["approval_id"]
    inputs = copy.deepcopy(
        parse_strict_json((_REAL_STORE / policy_id / "review_inputs" / f"{approval_id}.json").read_bytes())
    )
    draft, jd_ir, validation = inputs["draft"], inputs["jd_ir"], inputs["validation"]
    ir_blk = {str(r["issue_id"]) for r in jd_ir["issues"] if r.get("severity") == "blocking"}
    jd_ir["issues"] = [{**r, "severity": "warning"} if str(r["issue_id"]) in ir_blk else r for r in jd_ir["issues"]]
    jd_ir["ir_sha256"] = sha256_json({k: v for k, v in jd_ir.items() if k != "ir_sha256"})
    draft["build_provenance"]["jd_ir_ref"]["ir_sha256"] = jd_ir["ir_sha256"]
    validation["jd_ir_ref"]["ir_sha256"] = jd_ir["ir_sha256"]
    draft["issues"] = [{**r, "severity": "warning"} if r.get("severity") == "blocking" else r for r in draft["issues"]]
    draft["draft_id"] = generate_opaque_id("DRF", [policy_id, utc_now_rfc3339()])
    draft["draft_sha256"] = compute_draft_hash(draft)
    validation["draft_sha256"] = draft["draft_sha256"]
    validation["issues_count"] = len(draft["issues"])
    validation["issue_counts"] = {"business": 0, "system": 0, "guidance": len(draft["issues"])}
    return draft, jd_ir, validation


class _SeqModel:
    provider_id = "offline"
    model_id = "offline-reviewer"
    model_version = "1.0"
    uses_network = False
    max_requests_per_generate = 1

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate(self, task: str, payload: dict[str, Any], schema: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        self.calls.append({"task": task, "payload": payload})
        return self._responses.pop(0)


class _FakeNotableClient:
    def __init__(self) -> None:
        self.sheets: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.records: dict[str, list[dict[str, Any]]] = {}
        self._seq = 0

    def _id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def list_sheets(self):
        return list(self.sheets.values())

    def create_sheet(self, name, fields):
        sid = self._id("SH")
        doc = {"id": sid, "name": name}
        self.sheets[sid] = doc
        self.fields[sid] = [{"name": f["name"], "type": f.get("type", "text")} for f in fields]
        self.records[sid] = []
        return doc

    def list_fields(self, sid):
        return list(self.fields.get(sid) or [])

    def create_field(self, sid, name, field_type="text"):
        self.fields.setdefault(sid, []).append({"name": name, "type": field_type})
        return {"name": name, "type": field_type}

    def list_all_records(self, sid, *, max_results=100):
        return [{"id": r["id"], "fields": dict(r["fields"])} for r in self.records.get(sid) or []]

    def create_records(self, sid, records, *, batch_size=100):
        for item in records:
            self.records[sid].append({"id": self._id("REC"), "fields": dict(item["fields"])})
        return len(records)

    def update_records(self, sid, records, *, batch_size=100):
        by_id = {r["id"]: r for r in self.records.get(sid) or []}
        for item in records:
            by_id[item["id"]]["fields"].update(item["fields"])
        return len(records)


def test_clean_draft_passes_in_single_call():
    draft, jd_ir, validation = _load_clean_bundle()
    model = _SeqModel([{"overall_assessment": "无实质语义问题", "issues": []}])

    res = run_review_and_controlled_repair(draft, jd_ir, validation, model=model, owner_staff_id="hr-1")
    assert res["outcome"] == "PASSED"
    assert res["repair_rounds"] == 0
    assert len(model.calls) == 1
    assert res["diff"] == []
    assert res["final_draft"]["draft_sha256"] == draft["draft_sha256"]


def test_auto_repair_evidence_standard_and_disable_hard_filter():
    draft, jd_ir, validation = _load_clean_bundle()
    crit_std = next(c for c in draft["proposed_criteria"] if c.get("evidence_standard", {}).get("required_facts"))
    old_facts = list(crit_std["evidence_standard"]["required_facts"])
    new_facts = [old_facts[0].replace("主导", "负责") if "主导" in old_facts[0] else old_facts[0] + "（按原文负责强度核验）"]

    hard_cid = draft["proposed_hard_filter_ids"][0]
    jd_text = draft["sources"][0]["content"]
    quote = jd_text.splitlines()[1].strip() or jd_text[:20]

    model = _SeqModel([
        # 1. Reviewer finds 2 auto-fixable issues.
        {
            "overall_assessment": "发现2处可自动修正问题",
            "issues": [
                {
                    "category": "EVIDENCE_BOUNDARY_ERROR",
                    "severity": "MAJOR",
                    "criterion_id": crit_std["criterion_id"],
                    "criterion_name": crit_std["name"],
                    "field": "evidence_standard.required_facts",
                    "jd_quote": quote,
                    "observed_policy_text": old_facts[0],
                    "reason": "证据口径略偏严",
                    "suggested_fix": "按原文调整",
                },
                {
                    "category": "THRESHOLD_MISMATCH",
                    "severity": "MAJOR",
                    "criterion_id": hard_cid,
                    "criterion_name": "硬门槛项",
                    "field": "is_hard_filter",
                    "jd_quote": quote,
                    "observed_policy_text": "is_hard_filter=true",
                    "reason": "无需设为硬门槛",
                    "suggested_fix": "改为false",
                },
            ],
        },
        # 2. Repair generates whitelisted patch.
        {
            "operations": [
                {
                    "operation": "UPDATE_EVIDENCE_STANDARD",
                    "issue_ids": ["REV-001"],
                    "criterion_id": crit_std["criterion_id"],
                    "field": "required_facts",
                    "expected_old_text": None,
                    "new_text": None,
                    "expected_old_list": old_facts,
                    "new_list": new_facts,
                    "reason": "恢复原文强度",
                },
                {
                    "operation": "DISABLE_HARD_FILTER",
                    "issue_ids": ["REV-002"],
                    "criterion_id": hard_cid,
                    "field": "is_hard_filter",
                    "expected_old_text": "true",
                    "new_text": "false",
                    "expected_old_list": None,
                    "new_list": None,
                    "reason": "取消误设硬门槛",
                },
            ],
        },
        # 3. Regression check accepts both repairs with no new defects.
        {
            "issue_resolutions": [
                {"issue_id": "REV-001", "resolution_status": "RESOLVED", "reason": "已修正"},
                {"issue_id": "REV-002", "resolution_status": "RESOLVED", "reason": "已移出硬门槛"},
            ],
            "new_issues": [],
        },
    ])

    res = run_review_and_controlled_repair(draft, jd_ir, validation, model=model, owner_staff_id="hr-1")
    assert res["outcome"] == "PASSED_AFTER_REPAIR"
    assert res["repair_rounds"] == 1
    assert len(res["diff"]) == 2
    assert len(model.calls) == 3
    assert "AI已自动修正 2 处" in res["summary_text"]
    assert hard_cid not in res["final_draft"]["proposed_hard_filter_ids"]
    repaired_c = next(c for c in res["final_draft"]["proposed_criteria"] if c["criterion_id"] == crit_std["criterion_id"])
    assert repaired_c["evidence_standard"]["required_facts"] == new_facts


def test_invalid_patch_and_regression_failure_roll_back_atomically():
    draft, jd_ir, validation = _load_clean_bundle()
    crit = draft["proposed_criteria"][0]
    auth = [{
        "issue_id": "REV-001",
        "category": "EVIDENCE_BOUNDARY_ERROR",
        "severity": "MAJOR",
        "criterion_id": crit["criterion_id"],
        "field": "evidence_standard.partial_rule",
        "auto_fixable": True,
    }]

    # 1. Wrong expected_old_text -> rejected cleanly.
    bad_old = apply_controlled_patch(
        draft, jd_ir, validation,
        {
            "base_draft_sha256": draft["draft_sha256"],
            "operations": [{
                "operation": "UPDATE_EVIDENCE_STANDARD",
                "issue_ids": ["REV-001"],
                "criterion_id": crit["criterion_id"],
                "field": "partial_rule",
                "expected_old_text": "完全不存在的旧文本",
                "new_text": "新文本",
                "expected_old_list": None,
                "new_list": None,
                "reason": "test",
            }],
        },
        auth,
        reviewed_by="dingtalk:hr-1",
    )
    assert bad_old["applied"] is False
    assert "OLD_VALUE_MISMATCH" in bad_old["error"]

    # 2. Forbidden field -> rejected cleanly.
    bad_field = apply_controlled_patch(
        draft, jd_ir, validation,
        {
            "base_draft_sha256": draft["draft_sha256"],
            "operations": [{
                "operation": "UPDATE_CRITERION_TEXT",
                "issue_ids": ["REV-001"],
                "criterion_id": crit["criterion_id"],
                "field": "level",
                "expected_old_text": "must",
                "new_text": "preferred",
                "expected_old_list": None,
                "new_list": None,
                "reason": "test",
            }],
        },
        auth,
        reviewed_by="dingtalk:hr-1",
    )
    assert bad_field["applied"] is False
    assert "FIELD_FORBIDDEN" in bad_field["error"]

    # 3. Regression introduces new MAJOR issue -> atomic rollback to original draft.
    old_partial = crit["evidence_standard"]["partial_rule"]
    jd_text = draft["sources"][0]["content"]
    quote = jd_text.splitlines()[1].strip() or jd_text[:20]
    model = _SeqModel([
        {
            "overall_assessment": "问题1",
            "issues": [{
                "category": "EVIDENCE_BOUNDARY_ERROR",
                "severity": "MAJOR",
                "criterion_id": crit["criterion_id"],
                "criterion_name": crit["name"],
                "field": "evidence_standard.partial_rule",
                "jd_quote": quote,
                "observed_policy_text": old_partial,
                "reason": "边界模糊",
                "suggested_fix": "改写",
            }],
        },
        {
            "operations": [{
                "operation": "UPDATE_EVIDENCE_STANDARD",
                "issue_ids": ["REV-001"],
                "criterion_id": crit["criterion_id"],
                "field": "partial_rule",
                "expected_old_text": old_partial,
                "new_text": "改坏后的部分证据规则",
                "expected_old_list": None,
                "new_list": None,
                "reason": "尝试修改",
            }],
        },
        {
            "issue_resolutions": [{"issue_id": "REV-001", "resolution_status": "RESOLVED", "reason": "ok"}],
            "new_issues": [{"severity": "MAJOR", "criterion_id": crit["criterion_id"], "reason": "引入新语义冲突"}],
        },
    ])
    res = run_review_and_controlled_repair(draft, jd_ir, validation, model=model, owner_staff_id="hr-1")
    assert res["error"] == "REGRESSION_REJECTED"
    assert res["final_draft"]["draft_sha256"] == draft["draft_sha256"]
    assert res["diff"] == []


def test_ungrounded_quote_and_missing_req_block_without_autorepair(tmp_path: Path, monkeypatch):
    draft, jd_ir, validation = _load_clean_bundle()

    def _fake_build(jd_text, *, role_id, role_name, policy_id, base_version=None, model=None, config=None):
        d = copy.deepcopy(draft)
        v = copy.deepcopy(validation)
        d["policy_id"] = policy_id
        d["role_id"] = role_id
        d["role_name"] = role_name
        d["draft_sha256"] = compute_draft_hash(d)
        v["draft_sha256"] = d["draft_sha256"]
        return {"draft": d, "jd_ir": jd_ir, "validation": v}

    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _fake_build)
    model = _SeqModel([
        {
            "overall_assessment": "遗漏核心要求",
            "issues": [{
                "category": "MISSING_REQUIREMENT",
                "severity": "BLOCKING",
                "criterion_id": None,
                "criterion_name": "缺失资格",
                "field": "missing",
                "jd_quote": "完全不在原文中的虚构引文",
                "observed_policy_text": "无",
                "reason": "遗漏关键要求",
                "suggested_fix": "请HR补充",
            }],
        },
    ])
    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    client = _FakeNotableClient()
    svc = PolicyLifecycleService(registry=reg, notable_pusher=lambda _ids: {"ok": True})
    out = svc.register_policy_from_jd("岗位：测试\n负责日常事务。", position_title="测试岗", owner_staff_id="hr-1", model=model)
    assert out["status"] == "PENDING_BLOCKING_REVIEW"
    assert out["semantic_review"]["repair_rounds"] == 0
    assert out["semantic_review"]["outcome"] == "BLOCKED_NEEDS_HR"
    assert len(model.calls) == 1

    # Sync to Notable and confirm review_notes appear in 待关注/阻塞提醒.
    engine = PolicyNotableSyncEngine(reg, client, lifecycle=svc)
    engine.sync_once(direction="push")
    sid = next(s["id"] for s in client.list_sheets() if s["name"] == POLICY_SHEET_NAME)
    alert_cell = client.records[sid][0]["fields"]["待关注/阻塞提醒"]
    assert "【AI审校-阻塞】" in alert_cell


def test_temp_policy_runs_reviewer_and_applies_repaired_draft(monkeypatch):
    if "pymysql" not in sys.modules:
        import types

        fake_pymysql = types.ModuleType("pymysql")
        fake_pymysql.cursors = types.SimpleNamespace(DictCursor=object)
        monkeypatch.setitem(sys.modules, "pymysql", fake_pymysql)

    from rn.agent.temp_policy import build_temp_policy_from_jd

    draft, jd_ir, validation = _load_clean_bundle()
    hard_cid = draft["proposed_hard_filter_ids"][0]
    jd_text = draft["sources"][0]["content"]
    quote = jd_text.splitlines()[1].strip() or jd_text[:20]

    def _fake_build(jd_text, *, role_id, role_name, policy_id, model=None, config=None):
        d = copy.deepcopy(draft)
        v = copy.deepcopy(validation)
        d["policy_id"] = policy_id
        d["role_id"] = role_id
        d["role_name"] = role_name
        d["draft_sha256"] = compute_draft_hash(d)
        v["draft_sha256"] = d["draft_sha256"]
        return {"draft": d, "jd_ir": jd_ir, "validation": v}

    monkeypatch.setattr("rn.agent.temp_policy.build_policy_v2_draft", _fake_build)
    model = _SeqModel([
        {
            "overall_assessment": "误设硬门槛",
            "issues": [{
                "category": "THRESHOLD_MISMATCH",
                "severity": "MAJOR",
                "criterion_id": hard_cid,
                "criterion_name": "硬门槛项",
                "field": "is_hard_filter",
                "jd_quote": quote,
                "observed_policy_text": "is_hard_filter=true",
                "reason": "无需设为硬门槛",
                "suggested_fix": "改为false",
            }],
        },
        {
            "operations": [{
                "operation": "DISABLE_HARD_FILTER",
                "issue_ids": ["REV-001"],
                "criterion_id": hard_cid,
                "field": "is_hard_filter",
                "expected_old_text": "true",
                "new_text": "false",
                "expected_old_list": None,
                "new_list": None,
                "reason": "取消误设硬门槛",
            }],
        },
        {
            "issue_resolutions": [{"issue_id": "REV-001", "resolution_status": "RESOLVED", "reason": "已修正"}],
            "new_issues": [],
        },
    ])

    built = build_temp_policy_from_jd(
        jd_text,
        position_title="临时测试岗",
        owner_staff_id="hr-1",
        model=model,
    )
    assert built["semantic_review"]["outcome"] == "PASSED_AFTER_REPAIR"
    assert built["semantic_review"]["repair_rounds"] == 1
    assert built["semantic_review"]["repaired_count"] == 1
    assert hard_cid not in built["snapshot"]["hard_filter_ids"]


def test_enable_hard_filter_allows_major_cert_and_blocks_work_experience():
    from match.policy_evidence.contracts import compute_draft_hash

    draft, jd_ir, validation = _load_clean_bundle()
    hard_ids = list(draft.get("proposed_hard_filter_ids") or [])
    red_ids = set(draft.get("proposed_red_line_ids") or [])
    basis_by_cid = {b["criterion_id"]: b for b in draft["build_provenance"]["criterion_basis"]}

    # Simulate a missed hard-gate criterion by removing one non-prohibition hard filter from the draft.
    cid = next(
        h for h in hard_ids
        if h not in red_ids
        and basis_by_cid[h]["requirement_kind"] != "prohibition"
    )
    missed_draft = copy.deepcopy(draft)
    missed_draft["proposed_hard_filter_ids"] = [x for x in hard_ids if x != cid]
    missed_basis = next(b for b in missed_draft["build_provenance"]["criterion_basis"] if b["criterion_id"] == cid)
    missed_basis["requirement_kind"] = "major"
    missed_basis["explicit_level"] = "must"
    missed_basis["explicit_hard"] = False
    missed_basis["basis"] = "explicit_level"
    missed_draft["draft_sha256"] = compute_draft_hash(missed_draft)
    missed_validation = copy.deepcopy(validation)
    missed_validation["draft_sha256"] = missed_draft["draft_sha256"]

    auth = [{
        "issue_id": "REV-101",
        "category": "THRESHOLD_MISMATCH",
        "severity": "MAJOR",
        "criterion_id": cid,
        "field": "is_hard_filter",
        "auto_fixable": True,
    }]

    # 1. Blocked when requirement_kind is work_experience
    exp_draft = copy.deepcopy(missed_draft)
    next(b for b in exp_draft["build_provenance"]["criterion_basis"] if b["criterion_id"] == cid)["requirement_kind"] = "work_experience"
    exp_draft["draft_sha256"] = compute_draft_hash(exp_draft)
    exp_validation = copy.deepcopy(validation)
    exp_validation["draft_sha256"] = exp_draft["draft_sha256"]
    exp_res = apply_controlled_patch(
        exp_draft, jd_ir, exp_validation,
        {
            "base_draft_sha256": exp_draft["draft_sha256"],
            "operations": [{
                "operation": "ENABLE_HARD_FILTER",
                "issue_ids": ["REV-101"],
                "criterion_id": cid,
                "field": "is_hard_filter",
                "expected_old_text": "false",
                "new_text": "true",
                "expected_old_list": None,
                "new_list": None,
                "reason": "尝试将工作经验设为硬门槛应被拦截",
            }],
        },
        auth,
        reviewed_by="dingtalk:hr-1",
    )
    assert exp_res["applied"] is False
    assert "WORK_EXPERIENCE" in exp_res["error"]

    # 2. Allowed for missed major/certificate criterion
    ok_res = apply_controlled_patch(
        missed_draft, jd_ir, missed_validation,
        {
            "base_draft_sha256": missed_draft["draft_sha256"],
            "operations": [{
                "operation": "ENABLE_HARD_FILTER",
                "issue_ids": ["REV-101"],
                "criterion_id": cid,
                "field": "is_hard_filter",
                "expected_old_text": "false",
                "new_text": "true",
                "expected_old_list": None,
                "new_list": None,
                "reason": "补回专业硬门槛",
            }],
        },
        auth,
        reviewed_by="dingtalk:hr-1",
    )
    assert ok_res["applied"] is True
    assert cid in ok_res["draft"]["proposed_hard_filter_ids"]

