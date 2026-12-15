"""Offline integration tests for Recruiter-Na v0.3 Policy Evidence engine."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from match.policy_evidence import LocalJsonPolicyStore
from match.policy_evidence.policy_v2 import validate_policy_v2_snapshot
from rn.hiring_workflow_v5 import _hard_condition_line, _render_candidates
from rn.resume_screening.decision.policy_decision_adapter import (
    build_document_input_from_resume,
    decide_from_policy_report,
)
from rn.resume_screening.decision.policy_registry import PolicyRegistry
from rn.resume_screening.decision.screening_v5 import (
    HiringDecisionScreeningService,
    UnsupportedScreeningPolicy,
)


class _FakeProfileRepo:
    def __init__(self) -> None:
        self._items = {
            "PROFILE-91603AA55F6E": type("P", (), {"profile_id": "PROFILE-91603AA55F6E", "name": "检验技术员（应届）"})(),
            "PROFILE-412167F2937C": type("P", (), {"profile_id": "PROFILE-412167F2937C", "name": "检验技术员（社招）"})(),
        }

    def get(self, profile_id: str) -> Any:
        return self._items.get(profile_id)


class _FakeResumeRepo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def count(self) -> int:
        return len(self._rows)

    def search_candidates(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        return list(self._rows[:limit])

    def get_candidate(self, ref: str) -> dict[str, Any] | None:
        for row in self._rows:
            if str(row.get("_mysql_uid") or row.get("candidate_id") or "") == str(ref):
                return row
        return None


class _FakeJDRepo:
    pass


class _MockPolicyModel:
    uses_network = False
    provider_id = "mock"
    model_id = "mock-b3"
    model_version = "1.0"
    calls: list[dict[str, Any]] = []

    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self.requests: list[dict[str, Any]] = []

    def generate(self, task: str, payload: dict[str, Any], schema: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        self.requests.append(payload)
        return self._responder(payload)


def _request(title: str = "检验技术员（社招）", profile_id: str = "PROFILE-412167F2937C", extra: str = "") -> dict[str, Any]:
    return {
        "request_id": "REQ-TEST-001",
        "position_title": title,
        "request": {
            "profile_match": {"status": "MATCHED", "profile_id": profile_id},
            "fields": {
                "position_title": title,
                "location": "杭州",
                "extra_hard_requirements": extra,
            },
        },
        "jd": {"jd_id": "JD-001", "title": title},
    }


def test_migrated_inspection_policies_validate_and_resolve():
    registry = PolicyRegistry()
    store = LocalJsonPolicyStore(registry.store_root)
    for pid in ("POL-INSPECTION-FRESH", "POL-INSPECTION-EXP"):
        snap = store.load_snapshot(pid, version=1)
        validated = validate_policy_v2_snapshot(snap, verify_hash=True)
        assert validated["policy_id"] == pid
        assert validated["approval"]["review_kind"] == "business_approval"

    fresh = registry.resolve(_request("检验技术员（应届）", "PROFILE-91603AA55F6E"), _FakeProfileRepo().get("PROFILE-91603AA55F6E"))
    assert fresh is not None and fresh[0].policy_id == "POL-INSPECTION-FRESH"

    exp = registry.resolve(_request("检验技术员（社招）", "PROFILE-412167F2937C"), _FakeProfileRepo().get("PROFILE-412167F2937C"))
    assert exp is not None and exp[0].policy_id == "POL-INSPECTION-EXP"

    unfrozen = registry.resolve(_request("不存在的岗位", "PROFILE-UNKNOWN"), None)
    assert unfrozen is None


def test_decide_from_policy_report_veto_or_group_red_line_and_delta():
    snapshot = {
        "policy_id": "POL-CUSTOM",
        "version": 1,
        "hard_filter_ids": ["C1", "C2", "C3"],
        "red_line_ids": ["R1"],
        "groups": [{"group_id": "G1", "operator": "or", "criterion_ids": ["C2", "C3"]}],
        "criteria": [
            {"criterion_id": "C1", "name": "学历要求", "dimension": "qualification", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "本科"},
            {"criterion_id": "C2", "name": "临床经验", "dimension": "experience", "level": "must", "verification_methods": ["resume"], "group_id": "G1", "definition": "临床经验"},
            {"criterion_id": "C3", "name": "生信经验", "dimension": "experience", "level": "must", "verification_methods": ["resume"], "group_id": "G1", "definition": "生信经验"},
            {"criterion_id": "R1", "name": "禁止纯科研", "dimension": "qualification", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "纯科研无临床"},
            {"criterion_id": "C4", "name": "SOP能力", "dimension": "capability", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "SOP"},
            {"criterion_id": "C5", "name": "抗压", "dimension": "trait", "level": "must", "verification_methods": ["interview"], "group_id": None, "definition": "抗压"},
            {"criterion_id": "C6", "name": "证书原件", "dimension": "qualification", "level": "must", "verification_methods": ["document"], "group_id": None, "definition": "证书原件"},
        ],
    }
    base_assessments = [
        {"criterion_id": "C1", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "本科学历"}}]},
        {"criterion_id": "C2", "criterion_result": "not_satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "无临床经验"}}]},
        {"criterion_id": "C3", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "3年生信经验"}}]},
        {"criterion_id": "R1", "criterion_result": "unknown", "evidence_status": "none", "red_line_state": "unconfirmed", "channel_status": {"resume": "processed"}, "evidence": [], "reasoning_summary": "简历未提及科研或临床限制"},
        {"criterion_id": "C4", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "熟悉SOP流程"}}]},
        {"criterion_id": "C5", "criterion_result": "unknown", "evidence_status": "none", "channel_status": {"interview": "pending"}, "evidence": []},
        {"criterion_id": "C6", "criterion_result": "unknown", "evidence_status": "none", "channel_status": {"document": "pending"}, "evidence": []},
    ]
    report = {"status": "complete", "assessments": base_assessments}
    facts = {"candidate_id": "CAND-1", "name": "张三"}
    req = _request("生信医学经理", "PROFILE-X", extra="能接受出差")

    # OR group has C2 failed + C3 satisfied -> PASS!
    decision = decide_from_policy_report(snapshot, report, facts, request=req)
    assert decision["decision"] == "pass"
    assert decision["matched_tag_count"] == 2  # C3 + C4 (C5 is trait, excluded)
    assert decision["applicable_tag_count"] == 3  # C2, C3, C4
    assert any(x["item"] == "能接受出差" for x in decision["needs_verification"])
    assert any(x["item"] == "证书原件" for x in decision["needs_verification"])
    assert any(x["item"] == "禁止纯科研" and "未提及科研或临床限制" in x["reason"] for x in decision["needs_verification"])
    assert any(x["item"] == "抗压" for x in decision["interview_focus"])
    assert "生信经验：3年生信经验" in decision["recommendation_reasons"]
    assert all("抗压" not in r for r in decision["recommendation_reasons"])

    # Dynamic hard condition rendering works for non-inspection roles
    line = _hard_condition_line(decision["hard_check_summary"])
    assert "学历要求✅" in line
    assert "检验资格证" not in line

    # If both C2 and C3 in OR group are confirmed not_satisfied -> FAIL
    both_fail = json.loads(json.dumps(report))
    both_fail["assessments"][2]["criterion_result"] = "not_satisfied"
    fail_decision = decide_from_policy_report(snapshot, both_fail, facts, request=req)
    assert fail_decision["decision"] == "fail"

    # Red line fact_supported -> FAIL
    red_hit = json.loads(json.dumps(report))
    red_hit["assessments"][3]["red_line_state"] = "fact_supported"
    red_decision = decide_from_policy_report(snapshot, red_hit, facts, request=req)
    assert red_decision["decision"] == "fail"


def test_screening_service_policy_evidence_e2e_and_retry(tmp_path: Path):
    resumes = [
        {
            "candidate_id": "CAND-PASS",
            "name": "李四",
            "_mysql_uid": "101",
            "location": "杭州",
            "degree": "本科",
            "raw_text": "本科学历，医学检验技术专业，持有检验士资格证，期望工作地点杭州。在医院检验科工作2年，严格按SOP执行标本检测。",
        },
        {
            "candidate_id": "CAND-FAIL-MODEL",
            "name": "王五",
            "_mysql_uid": "102",
            "location": "杭州",
            "degree": "本科",
            "raw_text": "本科学历，持有检验士资格证，杭州。",
        },
    ]

    def respond(payload: dict[str, Any]) -> dict[str, Any]:
        seg0 = payload["segments"][0]
        if "医学检验技术" not in seg0["text"]:
            raise RuntimeError("transient network error")
        seg_id = seg0["source_id"]
        rows = []
        for c in payload["criteria"]:
            if c["prohibited_fact"]:
                rows.append({
                    "criterion_id": c["criterion_id"],
                    "criterion_result": "unknown",
                    "evidence_status": "none",
                    "evidence": [],
                    "reasoning_summary": "未提及禁止情形",
                })
            else:
                rows.append({
                    "criterion_id": c["criterion_id"],
                    "criterion_result": "satisfied",
                    "evidence_status": "confirmed",
                    "evidence": [{"source_id": seg_id, "quote": "本科学历，医学检验技术专业"}],
                    "reasoning_summary": "对照简历原文",
                })
        return {"assessments": rows}

    model = _MockPolicyModel(respond)
    service = HiringDecisionScreeningService(
        resume_repo=_FakeResumeRepo(resumes),
        profile_repo=_FakeProfileRepo(),
        jd_repo=_FakeJDRepo(),
        policy_model=model,
        run_root=tmp_path / "runs",
    )

    # Unfrozen role raises UnsupportedScreeningPolicy
    with pytest.raises(UnsupportedScreeningPolicy):
        service.screen_request(_request("未知岗位", "PROFILE-NONE"))

    res = service.screen_request(_request())
    assert res["pass_count"] == 1
    assert res["technical_failure_count"] == 1
    rec = res["recommendations"][0]
    assert rec["candidate_id"] == "CAND-PASS"
    assert rec["tag_match_source"] == "policy_evidence"
    assert rec["hard_check_summary"]["mode"] == "policy_v2"

    # Trace artifacts written
    trace_dir = Path(res["trace_dir"])
    assert (trace_dir / "policy_snapshot.json").exists()
    assert (trace_dir / "candidates" / "CAND-PASS" / "review_report.json").exists()
    assert (trace_dir / "candidates" / "CAND-FAIL-MODEL" / "technical_failure.json").exists()

    # Dynamic card rendering
    rendered = _render_candidates(_request(), res["recommendations"])
    assert "李四" in rendered
    assert "学历要求✅" in rendered


def test_build_document_input_synthesizes_when_raw_text_missing():
    doc = build_document_input_from_resume(
        {"candidate_id": "C-NO-RAW", "skills": ["PCR", "ELISA"]},
        {"candidate_id": "C-NO-RAW", "degree": "本科", "location": "杭州"},
    )
    assert doc["authorized_for_analysis"] is True
    assert "本科" in doc["source"]
    assert "PCR" in doc["source"]


def test_engine_toggle_v5_legacy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("RECRUITER_SCREENING_ENGINE", "v5_legacy")
    service = HiringDecisionScreeningService(
        resume_repo=_FakeResumeRepo([]),
        profile_repo=_FakeProfileRepo(),
        jd_repo=_FakeJDRepo(),
        run_root=tmp_path / "runs",
    )
    assert service.engine == "v5_legacy"
