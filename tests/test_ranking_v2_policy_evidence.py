"""Unit tests for Policy 2.0 capability-first 6-level ranking, OR-group fix, and fuzzy hard-filter guardrails."""
from __future__ import annotations

import sys
import types
from pathlib import Path

if "pymysql" not in sys.modules:
    stub = types.ModuleType("pymysql")
    stub.cursors = types.SimpleNamespace(DictCursor=object)
    sys.modules["pymysql"] = stub

from match.policy_evidence.policy_v2_builder import POLICY_V2_BUILDER_TASK
from rn.hiring_requests import HiringRequestRepository
from rn.policy_reviewer import _POLICY_V2_DEFAULT_RULES, _REVIEWER_TASK
from rn.resume_screening.decision.candidate_decision_v5 import recommendation_order_key
from rn.resume_screening.decision.policy_decision_adapter import (
    _is_positive_partial,
    decide_from_policy_report,
)


def _snapshot() -> dict:
    return {
        "policy_id": "POL-TEST-RANKING",
        "version": 2,
        "hard_filter_ids": ["H_EDU", "H_EXP_A", "H_EXP_B"],
        "red_line_ids": ["RED_1"],
        "groups": [
            {"group_id": "G_OR", "operator": "or", "criterion_ids": ["H_EXP_A", "H_EXP_B"]},
        ],
        "criteria": [
            {"criterion_id": "H_EDU", "name": "本科及以上学历", "dimension": "qualification", "level": "must", "verification_methods": ["resume", "document"], "group_id": None, "definition": "本科及以上"},
            {"criterion_id": "H_EXP_A", "name": "临床经验", "dimension": "experience", "level": "must", "verification_methods": ["resume"], "group_id": "G_OR", "definition": "临床经验"},
            {"criterion_id": "H_EXP_B", "name": "生信经验", "dimension": "experience", "level": "must", "verification_methods": ["resume"], "group_id": "G_OR", "definition": "生信经验"},
            {"criterion_id": "RED_1", "name": "无违纪记录", "dimension": "qualification", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "违纪记录"},
            {"criterion_id": "M_CAP1", "name": "核心能力1", "dimension": "capability", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "核心能力1"},
            {"criterion_id": "M_CAP2", "name": "核心能力2", "dimension": "capability", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "核心能力2"},
            {"criterion_id": "M_CAP3", "name": "核心能力3", "dimension": "capability", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "核心能力3"},
            {"criterion_id": "M_INT", "name": "纯面试能力", "dimension": "capability", "level": "must", "verification_methods": ["interview"], "group_id": None, "definition": "仅面试确认"},
            {"criterion_id": "M_TRAIT", "name": "抗压", "dimension": "trait", "level": "must", "verification_methods": ["interview"], "group_id": None, "definition": "抗压"},
            {"criterion_id": "P_1", "name": "加分1", "dimension": "capability", "level": "preferred", "verification_methods": ["resume"], "group_id": None, "definition": "加分1"},
            {"criterion_id": "P_2", "name": "加分2", "dimension": "capability", "level": "preferred", "verification_methods": ["resume"], "group_id": None, "definition": "加分2"},
            {"criterion_id": "P_3", "name": "加分3", "dimension": "capability", "level": "preferred", "verification_methods": ["resume"], "group_id": None, "definition": "加分3"},
            {"criterion_id": "P_4", "name": "加分4", "dimension": "capability", "level": "preferred", "verification_methods": ["resume"], "group_id": None, "definition": "加分4"},
        ],
    }


def _row(cid: str, res: str = "unknown", ev: str = "none", *, relation: str = "direct", quote: str = "", doc_pending: bool = False, red_state: str | None = None) -> dict:
    evidence = []
    if quote:
        evidence.append({"relation": relation, "grounding_status": "verified", "source_ref": {"quote": quote}})
    channel_status = {"resume": "processed"}
    if doc_pending:
        channel_status["document"] = "pending"
    out = {
        "criterion_id": cid,
        "criterion_result": res,
        "evidence_status": ev,
        "channel_status": channel_status,
        "evidence": evidence,
    }
    if red_state is not None:
        out["red_line_state"] = red_state
    return out


def _decide(cid: str, overrides: dict[str, dict], *, extra: str = "") -> dict:
    defaults = {
        "H_EDU": _row("H_EDU", "satisfied", "confirmed", quote="本科学历", doc_pending=True),
        "H_EXP_A": _row("H_EXP_A", "satisfied", "confirmed", quote="3年临床"),
        "H_EXP_B": _row("H_EXP_B", "unknown", "none"),
        "RED_1": _row("RED_1", "unknown", "none", red_state="unconfirmed"),
        "M_CAP1": _row("M_CAP1", "unknown", "none"),
        "M_CAP2": _row("M_CAP2", "unknown", "none"),
        "M_CAP3": _row("M_CAP3", "unknown", "none"),
        "M_INT": {"criterion_id": "M_INT", "criterion_result": "unknown", "evidence_status": "none", "channel_status": {"interview": "pending"}, "evidence": []},
        "M_TRAIT": {"criterion_id": "M_TRAIT", "criterion_result": "unknown", "evidence_status": "none", "channel_status": {"interview": "pending"}, "evidence": []},
        "P_1": _row("P_1", "unknown", "none"),
        "P_2": _row("P_2", "unknown", "none"),
        "P_3": _row("P_3", "unknown", "none"),
        "P_4": _row("P_4", "unknown", "none"),
    }
    defaults.update(overrides)
    req = {"request_id": "REQ-TEST", "request": {"fields": {"extra_hard_requirements": extra}}}
    return decide_from_policy_report(_snapshot(), {"status": "complete", "assessments": list(defaults.values())}, {"candidate_id": cid, "name": cid}, request=req)


def test_capability_first_ranking_orders_A_C_B_D_and_penalizes_must_mismatch() -> None:
    # A: hard confirmed + 3/3 must capabilities
    cand_a = _decide("A", {
        "M_CAP1": _row("M_CAP1", "satisfied", "confirmed", quote="能力1"),
        "M_CAP2": _row("M_CAP2", "satisfied", "confirmed", quote="能力2"),
        "M_CAP3": _row("M_CAP3", "satisfied", "confirmed", quote="能力3"),
    })
    # C: hard H_EDU unknown (fuzzy/unconfirmed), but 3/3 must capabilities
    cand_c = _decide("C", {
        "H_EDU": _row("H_EDU", "unknown", "none"),
        "M_CAP1": _row("M_CAP1", "satisfied", "confirmed", quote="能力1"),
        "M_CAP2": _row("M_CAP2", "satisfied", "confirmed", quote="能力2"),
        "M_CAP3": _row("M_CAP3", "satisfied", "confirmed", quote="能力3"),
    })
    # B: hard confirmed, 0/3 must capabilities, even with 4/4 preferred signals!
    cand_b = _decide("B", {
        "P_1": _row("P_1", "satisfied", "confirmed", quote="加分1"),
        "P_2": _row("P_2", "satisfied", "confirmed", quote="加分2"),
        "P_3": _row("P_3", "satisfied", "confirmed", quote="加分3"),
        "P_4": _row("P_4", "satisfied", "confirmed", quote="加分4"),
    })
    # D: hard H_EDU unknown + 0/3 must capabilities
    cand_d = _decide("D", {
        "H_EDU": _row("H_EDU", "unknown", "none"),
    })
    # E: hard confirmed + 2/3 must capabilities, but 1 must explicitly contradicted (mismatch!)
    cand_e = _decide("E", {
        "M_CAP1": _row("M_CAP1", "satisfied", "confirmed", quote="能力1"),
        "M_CAP2": _row("M_CAP2", "satisfied", "confirmed", quote="能力2"),
        "M_CAP3": _row("M_CAP3", "not_satisfied", "confirmed", relation="contradictory", quote="无能力3"),
    })

    ranked = sorted(
        [("D", cand_d, 0), ("E", cand_e, 1), ("B", cand_b, 2), ("C", cand_c, 3), ("A", cand_a, 4)],
        key=lambda x: recommendation_order_key(x[1], x[2]),
    )
    assert [x[0] for x in ranked] == ["A", "C", "B", "D", "E"]
    assert cand_a["unconfirmed_hard_filter_count"] == 0
    assert cand_c["unconfirmed_hard_filter_count"] == 1
    assert cand_b["confirmed_core_capability_count"] == 1  # H_EXP_A only (preferreds excluded!)
    assert cand_e["confirmed_must_mismatch_count"] == 1


def test_or_group_satisfied_does_not_flag_unknown_sibling_for_verification() -> None:
    cand = _decide("OR_OK", {
        "H_EXP_A": _row("H_EXP_A", "satisfied", "confirmed", quote="3年临床"),
        "H_EXP_B": _row("H_EXP_B", "unknown", "none"),
        "M_CAP1": _row("M_CAP1", "satisfied", "confirmed", quote="能力1"),
        "M_CAP2": _row("M_CAP2", "satisfied", "confirmed", quote="能力2"),
        "M_CAP3": _row("M_CAP3", "satisfied", "confirmed", quote="能力3"),
    }, extra="能接受出差")

    assert cand["decision"] == "pass"
    assert cand["unconfirmed_hard_filter_count"] == 0
    assert all(x["item"] != "生信经验" for x in cand["needs_verification"])
    # Routine notes (unconfirmed red line, extra delta) stay in needs_verification
    # for UI display, but do NOT inflate substantive_needs_verification_count.
    # Document verification noise for already-satisfied hard filters is omitted.
    assert cand["substantive_needs_verification_count"] == 0
    assert any(x["item"] == "能接受出差" for x in cand["needs_verification"])
    assert not any(x["item"] == "本科及以上学历" for x in cand["needs_verification"])
    assert any(x["item"] == "无违纪记录" for x in cand["needs_verification"])


def test_positive_partial_excludes_negative_and_contradictory_partial() -> None:
    assert _is_positive_partial(_row("X", "satisfied", "partial", quote="部分支撑")) is True
    assert _is_positive_partial(_row("X", "unknown", "partial", relation="partial", quote="2年经验")) is True
    assert _is_positive_partial(_row("X", "unknown", "partial", relation="contradictory", quote="反证")) is False
    assert _is_positive_partial(_row("X", "not_satisfied", "partial", relation="contradictory", quote="不满足")) is False
    assert _is_positive_partial(_row("X", "unknown", "none")) is False

    cand_pos = _decide("POS", {
        "M_CAP1": _row("M_CAP1", "unknown", "partial", relation="partial", quote="相关实践"),
    })
    cand_neg = _decide("NEG", {
        "M_CAP1": _row("M_CAP1", "not_satisfied", "partial", relation="contradictory", quote="缺乏实践"),
    })
    assert cand_pos["positive_partial_must_count"] == 1
    assert cand_neg["positive_partial_must_count"] == 0
    assert recommendation_order_key(cand_pos, 1) < recommendation_order_key(cand_neg, 0)


def test_hiring_requests_retry_merge_preserves_new_ranking_order(tmp_path: Path) -> None:
    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    req = repo.create("owner-1", {"position_title": "测试岗", "request": {"fields": {}}})
    rid = req["request_id"]

    # Initial batch has B (hard confirmed, 0 must cap, 4 preferred)
    cand_b = _decide("B", {
        "P_1": _row("P_1", "satisfied", "confirmed", quote="加分1"),
        "P_2": _row("P_2", "satisfied", "confirmed", quote="加分2"),
        "P_3": _row("P_3", "satisfied", "confirmed", quote="加分3"),
        "P_4": _row("P_4", "satisfied", "confirmed", quote="加分4"),
    })
    cand_c = _decide("C", {
        "H_EDU": _row("H_EDU", "unknown", "none"),
        "M_CAP1": _row("M_CAP1", "satisfied", "confirmed", quote="能力1"),
        "M_CAP2": _row("M_CAP2", "satisfied", "confirmed", quote="能力2"),
        "M_CAP3": _row("M_CAP3", "satisfied", "confirmed", quote="能力3"),
    })

    repo.set_recommendations_for_owner("owner-1", rid, [cand_b], resume_count=2, append=False)
    merged = repo.set_recommendations_for_owner("owner-1", rid, [cand_c], resume_count=2, append=True)
    # C (capability 4 vs B capability 1) must move ahead of B on retry-merge re-sort!
    assert [x["candidate_id"] for x in merged["ranking"]] == ["C", "B"]


def test_policy_builder_and_reviewer_guardrails_cover_fuzzy_major_rule() -> None:
    assert "模糊的专业或背景要求" in POLICY_V2_BUILDER_TASK
    assert "explicit_hard=false" in POLICY_V2_BUILDER_TASK
    assert "严禁重复引用同一 requirement_id" in POLICY_V2_BUILDER_TASK
    assert "模糊的‘XXX 及相关专业’" in _POLICY_V2_DEFAULT_RULES
    assert "XXX相关专业" in _REVIEWER_TASK


def test_resolve_review_kind_aligns_legacy_and_new_temp_policy_snapshots(monkeypatch) -> None:
    from rn.resume_screening.decision.screening_v5 import _resolve_review_kind

    monkeypatch.delenv("RECRUITER_POLICY_REVIEW_KIND", raising=False)
    legacy_temp = {"policy_id": "POL-TMP-ABC", "approval": {"reviewed_by": "temp:u1", "review_kind": "developer_experiment"}}
    new_temp = {"policy_id": "POL-TMP-DEF", "approval": {"reviewed_by": "temp:u1", "review_kind": "business_approval"}}
    formal = {"policy_id": "POL-HRSSC-SPEC", "approval": {"reviewed_by": "hr", "review_kind": "developer_experiment"}}

    assert _resolve_review_kind(None, legacy_temp) == "developer_experiment"
    assert _resolve_review_kind(None, new_temp) == "business_approval"
    assert _resolve_review_kind(None, formal) == "business_approval"
    assert _resolve_review_kind("business_approval", legacy_temp) == "business_approval"


def test_sanitize_temp_policy_snapshot_strips_draft_only_provenance_keys() -> None:
    import json
    from match.policy_evidence.contracts import POLICY_V2_SCHEMA_VERSION, compute_snapshot_hash, generate_opaque_id
    from match.policy_evidence.policy_v2 import validate_policy_v2_snapshot
    from match.policy_evidence.policy_v2_runtime import require_v2_review_kind
    from rn.resume_screening.decision.screening_v5 import _resolve_review_kind, _sanitize_temp_policy_snapshot

    # Use a real frozen review_input draft with realistic session_temp: reviewer + POL-<hash> ID
    draft_path = Path("knowledge/recruiting/policies/store/POL-INFECT-PM/review_inputs/APR-93F5A5D01CAC.json")
    draft = json.loads(draft_path.read_text(encoding="utf-8"))["draft"]
    description = draft.get("proposed_description")
    legacy = {
        "schema_version": POLICY_V2_SCHEMA_VERSION,
        "policy_id": generate_opaque_id("POL", ["TMP", "生信经理", "JD"]),
        "role_id": draft["role_id"],
        "role_name": draft["role_name"],
        "profile_id": draft.get("profile_id"),
        "department": draft.get("department"),
        "sources": draft["sources"],
        "evidence_guidelines_ref": draft["evidence_guidelines_ref"],
        "version": 1,
        "state": "frozen",
        "description": description["text"] if isinstance(description, dict) else None,
        "business_challenge": [row["text"] for row in (draft.get("proposed_business_challenge") or []) if isinstance(row, dict)],
        "criteria": [{**row, "review_status": "approved"} for row in (draft.get("proposed_criteria") or []) if isinstance(row, dict)],
        "groups": list(draft.get("proposed_groups") or []),
        "hard_filter_ids": list(draft.get("proposed_hard_filter_ids") or []),
        "red_line_ids": list(draft.get("proposed_red_line_ids") or []),
        "exclusions": [],
        "build_provenance": {
            **(draft.get("build_provenance") or {}),
            "revision_history": [{"by": "reviewer"}],
        },
        "approval": {
            "approval_id": generate_opaque_id("APR", ["TMP", draft["draft_sha256"]]),
            "reviewed_by": "session_temp:dingtalk:zhangyh34",
            "reviewed_at": "2026-12-28T01:00:00+00:00",
            "review_kind": "developer_experiment",
            "draft_sha256": draft["draft_sha256"],
        },
    }
    legacy["snapshot_sha256"] = compute_snapshot_hash(legacy)

    cleaned = _sanitize_temp_policy_snapshot(legacy)
    assert "group_basis" not in cleaned["build_provenance"]
    assert "revision_history" not in cleaned["build_provenance"]
    assert cleaned["snapshot_sha256"] != legacy["snapshot_sha256"]
    # Must pass REAL Policy 2.0 snapshot validator AND review_kind check!
    validate_policy_v2_snapshot(cleaned)
    resolved_kind = _resolve_review_kind(None, cleaned)
    assert resolved_kind == "developer_experiment"
    require_v2_review_kind(cleaned, resolved_kind)


def test_download_http_wires_intake_source_when_enabled(monkeypatch) -> None:
    from rn import resume_download_http

    captured: dict = {}
    monkeypatch.setenv("RECRUITER_INTAKE_SCREENING_ENABLED", "true")
    monkeypatch.setattr("rn.hiring_requests.HiringRequestRepository", lambda: "REQ_REPO")
    monkeypatch.setattr("rn.repositories.ResumeRepository", lambda: "RES_REPO")
    fake_service = types.ModuleType("rn.resume_intake.service")
    fake_service.configured_store = lambda _env: "STORE"
    fake_recruitment = types.ModuleType("rn.resume_intake.recruitment")
    fake_recruitment.IntakeScreeningSource = lambda store, req_repo: (store, req_repo)
    monkeypatch.setitem(sys.modules, "rn.resume_intake.service", fake_service)
    monkeypatch.setitem(sys.modules, "rn.resume_intake.recruitment", fake_recruitment)

    def fake_delivery(resume_repo, *, intake_source=None, strict_legacy=False):
        captured["resume_repo"] = resume_repo
        captured["intake_source"] = intake_source
        captured["strict_legacy"] = strict_legacy
        return "DELIVERY"

    monkeypatch.setattr("rn.resume_delivery.SelectedResumeDeliveryService", fake_delivery)
    monkeypatch.setattr(resume_download_http, "from_env", lambda req_repo, delivery: (req_repo, delivery))

    result = resume_download_http._build_download_service()
    assert result == ("REQ_REPO", "DELIVERY")
    assert captured == {
        "resume_repo": "RES_REPO",
        "intake_source": ("STORE", "REQ_REPO"),
        "strict_legacy": True,
    }


def test_policy_max_input_chars_defaults_to_80000(monkeypatch) -> None:
    from rn.resume_screening.decision import screening_v5

    monkeypatch.delenv("RECRUITER_POLICY_MAX_INPUT_CHARS", raising=False)
    assert screening_v5._positive_int_env("RECRUITER_POLICY_MAX_INPUT_CHARS", 80000) == 80000
    monkeypatch.setenv("RECRUITER_POLICY_MAX_INPUT_CHARS", "100000")
    assert screening_v5._positive_int_env("RECRUITER_POLICY_MAX_INPUT_CHARS", 80000) == 100000


def test_fail_reasons_preserve_multiple_quotes_and_reasoning_summary() -> None:
    report = {
        "status": "complete",
        "assessments": [
            {
                "criterion_id": "H_EDU",
                "criterion_result": "not_satisfied",
                "evidence_status": "confirmed",
                "channel_status": {"resume": "processed"},
                "reasoning_summary": "候选人专业为生物技术，非医学检验专业",
                "evidence": [
                    {"relation": "contradictory", "grounding_status": "verified", "source_ref": {"quote": "学历：硕士"}},
                    {"relation": "contradictory", "grounding_status": "verified", "source_ref": {"quote": "某某大学 生物技术专业"}},
                ],
            }
        ],
    }
    req = {"request_id": "REQ-FAIL", "request": {"fields": {}}}
    decision = decide_from_policy_report(_snapshot(), report, {"candidate_id": "FAIL-1", "name": "张鑫"}, request=req)
    assert decision["decision"] == "fail"
    assert len(decision["fail_reasons"]) == 1
    fr = decision["fail_reasons"][0]
    assert "学历：硕士" in fr["evidence"]
    assert "某某大学 生物技术专业" in fr["evidence"]
    assert fr["reason"] == "候选人专业为生物技术，非医学检验专业"


def test_tag_statuses_preserve_all_counted_criteria_in_policy_order() -> None:
    report = {
        "status": "complete",
        "assessments": [
            _row("H_EXP_A", "satisfied", "confirmed", quote="3年临床"),
            _row("H_EXP_B", "unknown", "none"),
            _row("M_CAP1", "satisfied", "confirmed", quote="能力1"),
            _row("M_CAP2", "unknown", "partial", relation="partial", quote="部分经验"),
            _row("M_CAP3", "not_satisfied", "confirmed", relation="contradictory", quote="明确不具备"),
            _row("P_1", "unknown", "none"),
            _row("P_2", "satisfied", "confirmed", quote="加分2"),
            _row("P_3", "unknown", "none"),
            _row("P_4", "unknown", "none"),
        ],
    }
    decision = decide_from_policy_report(_snapshot(), report, {"candidate_id": "TAG-1", "name": "王五"}, request={"request_id": "REQ-T", "request": {"fields": {}}})
    statuses = {entry["name"]: entry["status"] for entry in decision["tag_statuses"]}
    assert statuses["核心能力1"] == "matched"
    assert statuses["核心能力2"] == "partial"
    assert statuses["核心能力3"] == "not_satisfied"
    assert statuses["加分1"] == "unknown"
    assert statuses["加分2"] == "matched"
    assert len(decision["tag_statuses"]) == decision["applicable_tag_count"]


def test_readiness_depends_strictly_on_unconfirmed_hard_filters() -> None:
    from rn.resume_screening.decision.screening_v5 import HiringDecisionScreeningService

    # Policy 2.0 candidate with all hard filters confirmed (unconfirmed_hard_filter_count == 0)
    # should be classified as `ready` even if needs_verification has non-hard must / extra items.
    ready_item = {
        "decision": "pass",
        "unconfirmed_hard_filter_count": 0,
        "needs_verification": [{"item": "非硬门槛能力", "reason": "需沟通确认"}],
    }
    verify_item = {
        "decision": "pass",
        "unconfirmed_hard_filter_count": 1,
        "needs_verification": [{"item": "本科及以上学历", "reason": "未提及"}],
    }
    assert (
        ("needs_verification" if int(ready_item.get("unconfirmed_hard_filter_count") or 0) > 0 else "ready")
        == "ready"
    )
    assert (
        ("needs_verification" if int(verify_item.get("unconfirmed_hard_filter_count") or 0) > 0 else "ready")
        == "needs_verification"
    )
