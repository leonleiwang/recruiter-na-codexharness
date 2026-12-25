"""Opt-in model routing at the recruitment host boundary."""
from __future__ import annotations

import io
import json
from threading import Event

import pytest

from rn import host_tool
from rn.resume_screening.decision import decision_evidence_evaluator as decision_module
from rn.resume_screening.decision.decision_evidence_evaluator import DecisionEvidenceEvaluator
from rn.resume_screening.decision.semantic_evidence_evaluator import EvidenceEvaluationError
from rn.resume_screening.jd import intake as intake_module
from rn.resume_screening.jd.intake import HiringAnalysisError, HiringIntentAnalyzer


@pytest.fixture
def model_env(monkeypatch):
    monkeypatch.setenv("RECRUITER_LLM_BASE_URL", "https://example.test/compatible/v1")
    monkeypatch.setenv("RECRUITER_LLM_API_KEY", "fixture-only")
    monkeypatch.setenv("RECRUITER_LLM_API_MODE", "chat")
    monkeypatch.setenv("RECRUITER_LLM_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("RECRUITER_DECISION_MODEL", "qwen3.6-flash")
    monkeypatch.setenv("RECRUITER_DECISION_FALLBACK_MODELS", "qwen3.7-max")
    monkeypatch.setenv("RECRUITER_DECISION_MAX_MODELS", "2")
    monkeypatch.setenv("RECRUITER_DECISION_CONSISTENCY", "strict")
    monkeypatch.setenv("RECRUITER_INTAKE_PILOT_OWNERS", "staff-test, staff-second")
    monkeypatch.setenv("RECRUITER_DECISION_PILOT_OWNERS", "staff-decision")
    return monkeypatch


def test_model_pilot_requires_exact_owner_and_each_route_rolls_back_independently(model_env):
    assert HiringIntentAnalyzer.from_env("staff-test").model == "deepseek-v4.1-flash"
    assert DecisionEvidenceEvaluator.from_env("staff-test").model_chain() == ["qwen3.6-flash", "qwen3.7-max"]
    assert HiringIntentAnalyzer.from_env("staff-decision").model == "deepseek-v4-pro"
    assert DecisionEvidenceEvaluator.from_env("staff-decision").model_chain() == [
        "deepseek-v4.1-flash-1017", "qwen3.6-flash", "qwen3.7-max",
    ]
    assert HiringIntentAnalyzer.from_env("staff-test-suffix").model == "deepseek-v4-pro"
    assert DecisionEvidenceEvaluator.from_env("STAFF-DECISION").model_chain() == ["qwen3.6-flash", "qwen3.7-max"]
    assert HiringIntentAnalyzer.from_env().model == "deepseek-v4-pro"
    model_env.delenv("RECRUITER_INTAKE_PILOT_OWNERS")
    assert HiringIntentAnalyzer.from_env("staff-test").model == "deepseek-v4-pro"
    assert DecisionEvidenceEvaluator.from_env("staff-decision").model_chain()[0] == "deepseek-v4.1-flash-1017"


def test_intake_tries_all_three_models_once_on_recoverable_errors(model_env):
    parts = []
    def post(_url, _headers, payload, timeout):
        parts.append((payload["model"], timeout))
        if len(parts) < 3:
            raise EvidenceEvaluationError("LLM_HTTP_RETRYABLE", "fixture payload")
        return {"output_text": '{"profile_match":{"status":"NO_MATCH"}}'}
    model_env.setattr(intake_module, "_requests_post_json_once", post)

    analyzer = HiringIntentAnalyzer.from_env("staff-test")
    result = analyzer.analyze_initial("招聘前端工程师", [])
    assert result["profile_match"]["status"] == "NO_MATCH"
    assert [m for m, _ in parts] == ["deepseek-v4.1-flash", "deepseek-v4-flash-0731", "qwen3.6-flash"]
    assert all(0 < value <= limit for (_, value), limit in zip(parts, [15, 12, 18]))


@pytest.mark.parametrize("case", ["valid_no_match", "permanent_error"])
def test_intake_does_not_retry_business_results_or_permanent_errors(model_env, case, capsys):
    calls = []
    def post(_url, _headers, payload, _timeout):
        calls.append(payload["model"])
        if case == "permanent_error":
            raise EvidenceEvaluationError("LLM_HTTP_ERROR", "fixture-body-do-not-log")
        return {"output_text": '{"profile_match":{"status":"NO_MATCH"}}'}
    model_env.setattr(intake_module, "_requests_post_json_once", post)
    analyzer = HiringIntentAnalyzer.from_env("staff-test")
    if case == "permanent_error":
        with pytest.raises(HiringAnalysisError, match="LLM_HTTP_ERROR") as exc:
            analyzer._call("fixture prompt")
        assert "fixture-body-do-not-log" not in str(exc.value) + capsys.readouterr().err
    else:
        assert analyzer.analyze_initial("这里没有标准画像", [])["profile_match"]["status"] == "NO_MATCH"
    assert calls == ["deepseek-v4.1-flash"]


def test_intake_chain_deadline_remains_hard_when_provider_outlives_its_socket_timeout(model_env):
    model_env.setenv("RECRUITER_INTAKE_PILOT_TOTAL_SECONDS", "0.05")
    release = Event()
    finished = Event()
    calls = []
    def slow_post(_url, _headers, payload, _timeout):
        calls.append(payload["model"])
        try:
            release.wait(2)
            return {"output_text": "{}"}
        finally:
            finished.set()
    model_env.setattr(intake_module, "_requests_post_json_once", slow_post)

    try:
        with pytest.raises(HiringAnalysisError, match="LLM_PILOT_DEADLINE"):
            HiringIntentAnalyzer.from_env("staff-test")._call("fixture prompt")
        assert not finished.is_set()
        assert calls == ["deepseek-v4.1-flash"]
    finally:
        release.set()


def test_decision_pilot_preserves_two_pass_unknown_without_fallback(model_env):
    calls = []
    def post(_url, _headers, payload, timeout):
        calls.append((payload["model"], timeout))
        data = {
            "evaluation_status": "COMPLETE",
            "candidate_id": "fixture-resume",
            "policy_id": "fixture-policy",
            "hard_checks": {name: {"status": "unknown", "evidence": []}
                            for name in ("education", "certification", "location")},
            "red_line_assessments": [],
            "criteria_assessments": [],
        }
        return {"output_text": json.dumps(data)}
    model_env.setattr(decision_module, "_requests_post_json_once", post)
    evaluator = DecisionEvidenceEvaluator.from_env("staff-decision")
    first = evaluator.evaluate({"policy_id": "fixture-policy"}, {"candidate_id": "fixture-resume", "raw_text": ""})
    assert first["hard_checks"]["certification"]["status"] == "unknown"
    assert first["consistency"]["disagreement_count"] == 0
    assert [m for m, _ in calls] == ["deepseek-v4.1-flash-1017"] * 2
    assert all(0 < timeout <= 30 for _, timeout in calls)


def test_host_routes_by_verified_owner_and_keeps_voice_transcript_out_of_argv(model_env):
    model_env.setenv("RECRUITER_SCREENING_ENGINE", "v5_legacy")
    for name in ("ProfileRepository", "JDRepository", "ResumeRepository"):
        model_env.setattr(host_tool, name, object)
    class FakeRequestRepo:
        path = "fixture.sqlite3"
    model_env.setattr(host_tool, "HiringRequestRepository", FakeRequestRepo)
    model_env.setattr(host_tool, "ConversationMemoryStore", lambda _path: object())
    model_env.setattr(host_tool, "SelectedResumeDeliveryService", lambda _repo, *, intake_source=None, strict_legacy=False: object())
    model_env.setattr("rn.resume_downloads.from_env", lambda *_: None)
    model_env.setattr(host_tool, "HiringDecisionScreeningService", lambda **kwargs: kwargs["evaluator"])

    class Workflow:
        def __init__(self, **kwargs):
            self.llm = kwargs["llm_client"]
            self.screening = kwargs["screening_service"]

        def handle(self, owner, text, conversation):
            return owner, text, conversation, self.llm.model, self.screening.model_chain()[0]

    model_env.setattr(host_tool, "RecruiterAgentWorkflow", Workflow)
    model_env.setattr(host_tool.sys, "stdin", io.StringIO("查招聘进展"))
    result = host_tool._workflow_handle([
        "--owner", "staff-test", "--text-stdin", "--conversation-id", "fixture-conversation",
    ])
    assert result == (
        "staff-test", "查招聘进展", "fixture-conversation", "deepseek-v4-pro", "qwen3.6-flash",
    )
    result = host_tool._workflow_handle([
        "--owner", "staff-decision", "--text", "查招聘进展",
    ])
    assert result[:2] == ("staff-decision", "查招聘进展")
    assert result[3:] == ("deepseek-v4-pro", "deepseek-v4.1-flash-1017")


def test_decision_pilot_switches_only_the_failed_pass(model_env):
    calls = []
    def post(_url, _headers, payload, _timeout):
        calls.append(payload["model"])
        if len(calls) == 1:
            raise EvidenceEvaluationError("LLM_REQUEST_RETRYABLE", "fixture timeout")
        data = {
            "evaluation_status": "COMPLETE",
            "candidate_id": "fixture-resume",
            "policy_id": "fixture-policy",
            "hard_checks": {name: {"status": "unknown"}
                            for name in ("education", "certification", "location")},
            "red_line_assessments": [],
            "criteria_assessments": [],
        }
        return {"output_text": json.dumps(data)}
    model_env.setattr(decision_module, "_requests_post_json_once", post)
    evaluator = DecisionEvidenceEvaluator.from_env("staff-decision")
    result = evaluator.evaluate({"policy_id": "fixture-policy"}, {"candidate_id": "fixture-resume", "raw_text": ""})
    assert result["consistency"]["disagreement_count"] == 0
    assert calls == ["deepseek-v4.1-flash-1017", "qwen3.6-flash", "deepseek-v4.1-flash-1017"]


def test_host_rejects_oversized_voice_transcript_before_loading_business_repositories(monkeypatch):
    monkeypatch.setattr(host_tool.sys, "stdin", io.StringIO("字" * 8193))

    def unexpected_repository():
        pytest.fail("oversized transcript must be rejected before opening repositories")

    monkeypatch.setattr(host_tool, "ProfileRepository", unexpected_repository)
    with pytest.raises(ValueError, match="WORKFLOW_TEXT_TOO_LONG"):
        host_tool._workflow_handle(["--owner", "staff-test", "--text-stdin"])
