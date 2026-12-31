from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime"))

from rn.agent import AgentModelResponse, ConversationMemoryStore, RecruiterAgentWorkflow, ToolCall
from rn.hiring_requests import HiringRequestRepository
from rn.resume_screening.decision.policy_registry import PolicyRegistry


class ScriptedLLM:
    """Deterministic mock LLM returning scripted tool calls and responses."""

    def __init__(self, responses: list[AgentModelResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> AgentModelResponse:
        self.calls.append(list(messages))
        if not self._responses:
            return AgentModelResponse(content="DONE")
        return self._responses.pop(0)


class FakeIntakeStore:
    def __init__(self, positions: list[dict[str, Any]]) -> None:
        self._positions = positions

    def active_positions(self) -> list[dict[str, Any]]:
        return list(self._positions)

    def position(self, title: str, *, create: bool = False) -> int:
        norm = str(title or "").strip().casefold()
        for p in self._positions:
            aliases = p.get("aliases") or []
            if isinstance(aliases, str):
                aliases = json.loads(aliases)
            if norm in {str(p["position_name"]).casefold(), *(str(a).casefold() for a in aliases)}:
                return int(p["id"])
        raise ValueError("POSITION_NOT_FOUND")


class FakeIntakeSource:
    def __init__(self, positions: list[dict[str, Any]], matcher=None) -> None:
        self.store = FakeIntakeStore(positions)
        self.position_matcher = matcher


class FakeDownloadService:
    def url_for(self, request: dict[str, Any], candidate_id: str) -> str:
        return f"https://dl.example.test/{request['request_id']}/{candidate_id}.pdf?sig=abc"


class FakeDeliveryService:
    def __init__(self) -> None:
        self.prepared: list[str] = []

    def prepare(self, request: dict[str, Any]) -> dict[str, Any]:
        cid = str(request.get("selected_candidate_id") or "")
        self.prepared.append(cid)
        return {
            "file_path": f"/tmp/{cid}.pdf",
            "filename": f"{cid}.pdf",
            "fingerprint_sha256": "a" * 64,
        }


class FakeScreeningService:
    def __init__(self, trace_root: Path, *, recommendations: list[dict[str, Any]] | None = None, reject_count: int = 1) -> None:
        self.trace_root = trace_root
        self.recommendations = recommendations
        self.reject_count = reject_count
        self.seen_requests: list[dict[str, Any]] = []

    def screen_request(self, request: dict[str, Any], *, retry_only=None) -> dict[str, Any]:
        self.seen_requests.append(request)
        assert request["status"] == "SCREENING", f"Expected SCREENING before screen_request, got {request['status']}"
        run_dir = self.trace_root / f"run-{request['request_id']}"
        run_dir.mkdir(parents=True, exist_ok=True)
        policy_snapshot = {
            "policy_id": "POL-HRSSC-SPEC",
            "version": 1,
            "criteria": [
                {"criterion_id": "C-EDU", "name": "本科及以上学历", "level": "must"},
                {"criterion_id": "C-SS", "name": "社保公积金实操", "level": "must"},
            ],
            "hard_filter_ids": ["C-EDU"],
        }
        (run_dir / "policy_snapshot.json").write_text(json.dumps(policy_snapshot, ensure_ascii=False), encoding="utf-8")

        recs = self.recommendations if self.recommendations is not None else [
            {
                "recommendation_order": 1,
                "candidate_id": "CAND-1",
                "name": "候选人甲",
                "decision": "pass",
                "readiness": "ready",
                "needs_verification": [],
                "interview_focus": [],
                "recommendation_reasons": ["社保公积金实操：负责全集团五险一金增减员"],
                "matched_tag_count": 2,
                "matched_tag_names": ["本科及以上学历", "社保公积金实操"],
                "applicable_tag_count": 2,
                "hard_check_summary": {"items": [{"criterion_id": "C-EDU", "name": "本科及以上学历", "status": "pass"}]},
                "summary": {"current_position": "HRSSC专员", "degree": "本科", "total_work_years": 4, "location": "杭州"},
            },
            {
                "recommendation_order": 2,
                "candidate_id": "CAND-2",
                "name": "候选人乙",
                "decision": "pass",
                "readiness": "needs_verification",
                "needs_verification": [{"item": "社保公积金实操", "reason": "简历未明确写明"}],
                "interview_focus": [{"item": "社保公积金实操", "question_direction": "核实是否独立经手社保缴纳"}],
                "recommendation_reasons": ["员工服务：负责入转调离办理"],
                "matched_tag_count": 1,
                "matched_tag_names": ["本科及以上学历"],
                "applicable_tag_count": 2,
                "hard_check_summary": {"items": [{"criterion_id": "C-EDU", "name": "本科及以上学历", "status": "pass"}]},
                "summary": {"current_position": "人事专员", "degree": "本科", "total_work_years": 2, "location": "杭州"},
            },
            {
                "recommendation_order": 3,
                "candidate_id": "CAND-3",
                "name": "候选人丙",
                "decision": "pass",
                "readiness": "needs_verification",
                "needs_verification": [{"item": "社保公积金实操", "reason": "需确认"}],
                "interview_focus": [],
                "recommendation_reasons": [],
                "matched_tag_count": 1,
                "matched_tag_names": ["本科及以上学历"],
                "applicable_tag_count": 2,
                "hard_check_summary": {"items": []},
                "summary": {"current_position": "HR助理", "degree": "本科", "total_work_years": 1, "location": "杭州"},
            },
            {
                "recommendation_order": 4,
                "candidate_id": "CAND-4",
                "name": "候选人丁",
                "decision": "pass",
                "readiness": "ready",
                "needs_verification": [],
                "interview_focus": [],
                "recommendation_reasons": ["社保公积金实操"],
                "matched_tag_count": 2,
                "matched_tag_names": ["本科及以上学历", "社保公积金实操"],
                "applicable_tag_count": 2,
                "hard_check_summary": {"items": []},
                "summary": {"current_position": "HRSSC", "degree": "本科", "total_work_years": 3, "location": "杭州"},
            },
        ]

        # Write candidate trace files for evidence Q&A
        for c in recs:
            cdir = run_dir / "candidates" / c["candidate_id"]
            cdir.mkdir(parents=True, exist_ok=True)
            is_first = c["candidate_id"] == "CAND-1"
            review = {
                "assessments": [
                    {
                        "criterion_id": "C-EDU",
                        "criterion_result": "satisfied",
                        "evidence_status": "confirmed",
                        "evidence": [{"quote": "浙江大学 本科"}],
                        "reasoning_summary": "学历符合要求",
                    },
                    {
                        "criterion_id": "C-SS",
                        "criterion_result": "satisfied" if is_first else "unknown",
                        "evidence_status": "confirmed" if is_first else "none",
                        "evidence": [{"quote": "负责五险一金每月申报与增减员"}] if is_first else [],
                        "reasoning_summary": "有明确实操经历" if is_first else "简历未写明社保公积金实操经历",
                    },
                ]
            }
            (cdir / "review_report.json").write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
            (cdir / "candidate_decision.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
            facts = {
                "candidate_id": c["candidate_id"],
                "degree": "本科",
                "raw_text": f"候选人简历正文，手机：13800138000，邮箱：test@example.com，经历：{'社保公积金独立申报' if is_first else '入转调离员工服务'}",
            }
            (cdir / "resume_facts.json").write_text(json.dumps(facts, ensure_ascii=False), encoding="utf-8")

        return {
            "resume_count": len(recs) + self.reject_count,
            "evaluated_count": len(recs) + self.reject_count,
            "pass_count": len(recs),
            "reject_count": self.reject_count,
            "technical_failure_count": 0,
            "recommendations": recs,
            "failures": [],
            "attempted_candidate_ids": [c["candidate_id"] for c in recs],
            "trace_dir": str(run_dir),
        }


def _make_positions() -> list[dict[str, Any]]:
    return [
        {"id": 1, "position_name": "HRSSC专员", "aliases": '["HRSSC"]', "app_count": 13},
        {"id": 2, "position_name": "学科运营岗", "aliases": '["学科运营"]', "app_count": 13},
        {"id": 3, "position_name": "行政前台", "aliases": '[]', "app_count": 5},
    ]


def _make_workflow(tmp_path: Path, llm: ScriptedLLM, *, positions=None, matcher=None, screening=None):
    db_path = tmp_path / "requests.sqlite3"
    repo = HiringRequestRepository(db_path)
    memory = ConversationMemoryStore(db_path)
    delivery = FakeDeliveryService()
    downloads = FakeDownloadService()
    screen = screening or FakeScreeningService(tmp_path / "traces")
    intake = FakeIntakeSource(positions if positions is not None else _make_positions(), matcher=matcher)
    wf = RecruiterAgentWorkflow(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=screen,
        llm_client=llm,
        memory_store=memory,
        intake_source=intake,
        delivery_service=delivery,
        download_service=downloads,
    )
    return wf, repo, memory, delivery, screen


def test_list_supported_positions_excludes_internal_fields(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="list_supported_positions", arguments={})]),
        AgentModelResponse(content="目前支持 HRSSC专员 等岗位自动筛选。"),
    ])
    wf, _, _, _, _ = _make_workflow(tmp_path, llm)
    res = wf.handle("dingtalk:alice", "你现在能筛哪些岗位？", "conv-1")
    assert res["handled"] is True
    assert "HRSSC" in res["message"]
    tool_msg = json.loads(llm.calls[1][-1]["content"])
    assert any(p["position_name"] == "HRSSC专员" and p["candidate_count"] == 13 for p in tool_msg["supported_positions"])
    assert any(p["position_name"] == "行政前台" and p["candidate_count"] == 5 for p in tool_msg["positions_without_policy"])
    assert "decision_mode" not in json.dumps(tool_msg, ensure_ascii=False)


def test_confirm_then_screen_and_canonical_card_preserved(tmp_path: Path):
    llm = ScriptedLLM([
        # Turn 1: resolve + create_request + ask confirmation
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="resolve_position_and_policy", arguments={"query": "HRSSC"})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(content="已匹配 HRSSC专员（库中 13 人，默认近 6 个月），是否开始筛选？"),
        # Turn 2: user confirms -> start_screening; LLM tries to omit download link
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="start_screening", arguments={})]),
        AgentModelResponse(content="筛选好了，推荐前 3 个人。"),
    ])
    wf, repo, memory, _, screen = _make_workflow(tmp_path, llm)
    r1 = wf.handle("dingtalk:alice", "我想招一个HRSSC", "conv-1")
    assert r1["state"] == "JD_READY"
    assert "是否开始筛选" in r1["message"]
    assert screen.seen_requests == []

    r2 = wf.handle("dingtalk:alice", "可以，开始吧", "conv-1")
    assert r2["state"] == "REVIEWING_CANDIDATES"
    assert r2["decision_summary"]["evaluated_count"] == 5
    assert r2["decision_summary"]["ready_count"] == 2
    assert r2["decision_summary"]["needs_verification_count"] == 2
    assert r2["decision_summary"]["reject_count"] == 1
    # Canonical guard preserved overview + exact download links
    assert "本轮筛选总览" in r2["message"]
    assert "直接推荐 **2** 人" in r2["message"]
    assert "待核实推荐 **2** 人" in r2["message"]
    assert "硬门槛未通过 **1** 人" in r2["message"]
    assert "[查看个人简历](https://dl.example.test/" in r2["message"]
    assert len(memory.recent_turns("dingtalk:alice", "conv-1", limit=10)) == 4


def test_direct_screen_with_extra_requirements(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[
            ToolCall(id="c1", name="resolve_position_and_policy", arguments={"query": "HRSSC"}),
            ToolCall(id="c2", name="create_or_update_request", arguments={
                "position_title": "HRSSC专员",
                "position_id": 1,
                "extra_requirements": ["有社保公积金实操经验"],
                "resume_window_months": 3,
            }),
        ]),
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="start_screening", arguments={})]),
        AgentModelResponse(content="已开始并完成筛选。"),
    ])
    wf, repo, _, _, _ = _make_workflow(tmp_path, llm)
    res = wf.handle("dingtalk:alice", "直接帮我筛一下HRSSC，近3个月，最好有社保公积金实操经验", "conv-2")
    req = repo.get_for_owner("dingtalk:alice", res["request_id"])
    assert req is not None
    assert req["request"]["fields"]["extra_hard_requirements"] == ["有社保公积金实操经验"]
    assert req["request"]["fields"]["resume_window_months"] == 3
    assert "本轮筛选总览" in res["message"]


def test_pasted_jd_uses_position_matcher(tmp_path: Path):
    def matcher(jd_text, active_positions, title_hint=""):
        assert "五险一金" in jd_text
        return {"matched_position_ids": [1], "confidence": "high", "reason": "JD 内容高度匹配 HRSSC专员"}

    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="resolve_position_and_policy", arguments={
            "query": "共享中心专员",
            "jd_text": "负责员工入转调离及五险一金申报",
        })]),
        AgentModelResponse(content="已匹配到 HRSSC专员，库里 13 人。"),
    ])
    wf, _, _, _, _ = _make_workflow(tmp_path, llm, matcher=matcher)
    res = wf.handle("dingtalk:alice", "JD：负责员工入转调离及五险一金申报", "conv-jd")
    tool_msg = json.loads(llm.calls[1][-1]["content"])
    assert tool_msg["status"] == "MATCHED_READY"
    assert tool_msg["position_name"] == "HRSSC专员"
    assert "decision_mode" not in json.dumps(tool_msg, ensure_ascii=False)
    assert "HRSSC专员" in res["message"]


def test_position_without_policy_does_not_create_draft(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="resolve_position_and_policy", arguments={"query": "行政前台"})]),
        AgentModelResponse(content="行政前台目前库里有 5 份简历，但尚未配置正式 Policy。"),
    ])
    wf, repo, _, _, _ = _make_workflow(tmp_path, llm)
    res = wf.handle("dingtalk:alice", "帮我筛一下行政前台", "conv-3")
    tool_msg = json.loads(llm.calls[1][-1]["content"])
    assert tool_msg["status"] == "POSITION_WITHOUT_POLICY"
    assert tool_msg["candidate_count"] == 5
    assert repo.list_for_owner("dingtalk:alice") == []
    assert "尚未配置正式 Policy" in res["message"]


def test_ambiguous_position_match(tmp_path: Path):
    def matcher(jd_text, active_positions, title_hint=""):
        return {"matched_position_ids": [1, 2], "confidence": "medium", "reason": "多岗位接近"}

    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="resolve_position_and_policy", arguments={"query": "运营支持"})]),
        AgentModelResponse(content="匹配到多个岗位，请确认是 HRSSC专员 还是 学科运营岗。"),
    ])
    wf, _, _, _, _ = _make_workflow(tmp_path, llm, matcher=matcher)
    wf.handle("dingtalk:alice", "我想招个运营支持", "conv-4")
    tool_msg = json.loads(llm.calls[1][-1]["content"])
    assert tool_msg["status"] == "AMBIGUOUS_POSITION"
    assert len(tool_msg["candidate_positions"]) == 2


def test_evidence_qa_preserves_unknown_redacts_pii_and_blocks_unshown(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="start_screening", arguments={})]),
        AgentModelResponse(content="已推出前 3 人。"),
        # Ask about 1st, 2nd, and unshown 4th candidate
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="get_candidate_evidence", arguments={"candidate_refs": ["第1个", "第2个", "候选人丁"]})]),
        AgentModelResponse(content="第1位有明确社保公积金实操经历；第2位简历未写明（需核实），并非明确没有。"),
    ])
    wf, _, _, _, _ = _make_workflow(tmp_path, llm)
    wf.handle("dingtalk:alice", "直接筛HRSSC", "conv-ev")
    wf.handle("dingtalk:alice", "第1个和第2个有什么区别？顺便看下候选人丁", "conv-ev")

    tool_msg = json.loads(llm.calls[-1][-1]["content"])
    assert tool_msg["not_found_or_not_shown"] == ["候选人丁"]
    cands = tool_msg["candidates"]
    assert len(cands) == 2
    c1_ss = next(x for x in cands[0]["criteria_evidence"] if x["name"] == "社保公积金实操")
    c2_ss = next(x for x in cands[1]["criteria_evidence"] if x["name"] == "社保公积金实操")
    assert c1_ss["criterion_result"] == "satisfied"
    assert c2_ss["criterion_result"] == "unknown"
    assert c2_ss["evidence_status"] == "none"
    # PII must be redacted
    assert "13800138000" not in json.dumps(cands, ensure_ascii=False)
    assert "test@example.com" not in json.dumps(cands, ensure_ascii=False)


def test_next_batch_exhaustion_and_select_redeliver(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="start_screening", arguments={})]),
        AgentModelResponse(content="第1批"),
        AgentModelResponse(tool_calls=[ToolCall(id="c4", name="get_next_candidates", arguments={})]),
        AgentModelResponse(content="已全部推荐完"),
        AgentModelResponse(tool_calls=[ToolCall(id="c6", name="redeliver_resume", arguments={})]),
        AgentModelResponse(content="已补发简历"),
    ])
    wf, _, _, delivery, _ = _make_workflow(tmp_path, llm)
    r1 = wf.handle("dingtalk:alice", "筛HRSSC", "conv-5")
    assert len(r1["candidates"]) == 3
    r2 = wf.handle("dingtalk:alice", "换一批", "conv-5")
    assert len(r2["candidates"]) == 1
    assert r2["candidates"][0]["candidate_id"] == "CAND-4"
    r3 = wf.handle("dingtalk:alice", "再换一批", "conv-5")
    assert r3["state"] == "WAITING_HR_SOURCING"
    r4 = wf.handle("dingtalk:alice", "选第1个", "conv-5")
    assert r4["state"] == "SELECTED"
    assert r4["resume_delivery"]["filename"] == "CAND-4.pdf"
    r5 = wf.handle("dingtalk:alice", "没收到，补发一下简历", "conv-5")
    assert r5["resume_delivery"]["filename"] == "CAND-4.pdf"
    assert delivery.prepared == ["CAND-4", "CAND-4"]


def test_owner_isolation_and_memory_persistence(tmp_path: Path):
    llm1 = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(content="已为 Alice 创建需求。"),
    ])
    wf1, repo, memory, _, _ = _make_workflow(tmp_path, llm1)
    r_alice = wf1.handle("dingtalk:alice", "帮我建HRSSC需求", "conv-a")
    req_id = r_alice["request_id"]

    # Bob tries to delete Alice's request and view Alice's evidence
    llm2 = ScriptedLLM([
        AgentModelResponse(tool_calls=[
            ToolCall(id="c2", name="delete_my_request", arguments={"request_id": req_id}),
            ToolCall(id="c3", name="get_candidate_evidence", arguments={"candidate_refs": ["1"], "request_id": req_id}),
        ]),
        AgentModelResponse(content="无权限访问该需求。"),
    ])
    wf2, _, _, _, _ = _make_workflow(tmp_path, llm2)
    wf2.handle("dingtalk:bob", f"删除 {req_id}", "conv-b")
    assert repo.get_for_owner("dingtalk:alice", req_id) is not None
    assert "error" in json.loads(llm2.calls[1][-2]["content"])
    assert "error" in json.loads(llm2.calls[1][-1]["content"])
    # Bob's memory does not see Alice's turns
    assert memory.recent_turns("dingtalk:bob", "conv-a", limit=10) == []
    assert len(memory.recent_turns("dingtalk:alice", "conv-a", limit=10)) == 2


def test_retry_merges_resorts_unseen_tail_and_preserves_multi_run_evidence(tmp_path: Path):
    class RetryScreeningService:
        def __init__(self, trace_root: Path) -> None:
            self.trace_root = trace_root

        def _write_trace(self, run_dir: Path, recs: list[dict[str, Any]], tag: str) -> None:
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "policy_snapshot.json").write_text(json.dumps({
                "policy_id": "POL-HRSSC-SPEC",
                "version": 1,
                "criteria": [{"criterion_id": "C-SS", "name": "社保公积金实操", "level": "must"}],
            }, ensure_ascii=False), encoding="utf-8")
            for c in recs:
                cdir = run_dir / "candidates" / c["candidate_id"]
                cdir.mkdir(parents=True, exist_ok=True)
                (cdir / "review_report.json").write_text(json.dumps({
                    "assessments": [{
                        "criterion_id": "C-SS",
                        "criterion_result": "satisfied",
                        "evidence_status": "confirmed",
                        "evidence": [{"quote": f"{tag}:{c['candidate_id']}"}],
                        "reasoning_summary": f"来自 {tag}",
                    }]
                }, ensure_ascii=False), encoding="utf-8")
                (cdir / "candidate_decision.json").write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
                (cdir / "resume_facts.json").write_text(json.dumps({"candidate_id": c["candidate_id"], "raw_text": tag}, ensure_ascii=False), encoding="utf-8")

        def screen_request(self, request: dict[str, Any], *, retry_only=None) -> dict[str, Any]:
            if retry_only is None:
                run1 = self.trace_root / "run-1"
                recs = [
                    {"candidate_id": "C1", "name": "甲", "decision": "pass", "readiness": "ready", "matched_tag_count": 3, "needs_verification": [], "summary": {}},
                    {"candidate_id": "C2", "name": "乙", "decision": "pass", "readiness": "ready", "matched_tag_count": 3, "needs_verification": [], "summary": {}},
                    {"candidate_id": "C3", "name": "丙", "decision": "pass", "readiness": "ready", "matched_tag_count": 3, "needs_verification": [], "summary": {}},
                    {"candidate_id": "C4", "name": "丁", "decision": "pass", "readiness": "needs_verification", "matched_tag_count": 1, "needs_verification": [{"item": "社保", "reason": "待核实"}], "summary": {}},
                ]
                self._write_trace(run1, recs, "RUN1")
                return {
                    "resume_count": 6,
                    "evaluated_count": 5,
                    "pass_count": 4,
                    "reject_count": 1,
                    "technical_failure_count": 1,
                    "recommendations": recs,
                    "failures": [{"candidate_id": "C5", "source_resume_ref": "ref-5"}],
                    "attempted_candidate_ids": ["C1", "C2", "C3", "C4", "C5"],
                    "trace_dir": str(run1),
                }
            run2 = self.trace_root / "run-2"
            retried = [
                {"candidate_id": "C5", "name": "戊", "decision": "pass", "readiness": "ready", "matched_tag_count": 4, "needs_verification": [], "summary": {}},
            ]
            self._write_trace(run2, retried, "RUN2")
            return {
                "resume_count": 6,
                "evaluated_count": 1,
                "pass_count": 1,
                "reject_count": 0,
                "technical_failure_count": 0,
                "recommendations": retried,
                "failures": [],
                "attempted_candidate_ids": ["C5"],
                "trace_dir": str(run2),
            }

    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="start_screening", arguments={})]),
        AgentModelResponse(content="首批完成"),
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="retry_pending_evaluations", arguments={})]),
        AgentModelResponse(content="重试完成"),
        AgentModelResponse(tool_calls=[ToolCall(id="c4", name="get_candidate_evidence", arguments={"candidate_refs": ["甲", "戊"]})]),
        AgentModelResponse(content="两位均有明确证据"),
    ])
    wf, repo, _, _, _ = _make_workflow(tmp_path, llm, screening=RetryScreeningService(tmp_path / "retry-traces"))
    r1 = wf.handle("dingtalk:alice", "筛HRSSC", "conv-r")
    assert r1["decision_summary"]["technical_failure_count"] == 1
    assert [c["candidate_id"] for c in r1["candidates"]] == ["C1", "C2", "C3"]

    r2 = wf.handle("dingtalk:alice", "重试未完成的候选人", "conv-r")
    # Unseen tail re-sorted: stronger retried C5 (matched=4, ready) precedes C4 (matched=1, needs_verification)
    assert [c["candidate_id"] for c in r2["candidates"]] == ["C5", "C4"]
    assert "已完成 1 位待重试候选人评估" in r2["message"]
    assert "已合并至原候选池并重新排序" in r2["message"]
    assert "共评估 **6** 人" in r2["message"]
    assert "直接推荐 **4** 人" in r2["message"]
    assert "待核实推荐 **1** 人" in r2["message"]
    assert "待重试" not in r2["message"].split("### 👥")[0].split("本轮筛选总览")[1]
    assert r2["decision_summary"] == {
        "evaluated_count": 6,
        "pass_count": 5,
        "ready_count": 4,
        "needs_verification_count": 1,
        "reject_count": 1,
        "technical_failure_count": 0,
    }

    # Evidence Q&A finds BOTH run-1 candidate C1 and run-2 candidate C5
    wf.handle("dingtalk:alice", "对比甲和戊", "conv-r")
    ev_msg = json.loads(llm.calls[-1][-1]["content"])
    quotes = {c["name"]: c["criteria_evidence"][0]["quote"] for c in ev_msg["candidates"]}
    assert quotes == {"甲": "RUN1:C1", "戊": "RUN2:C5"}
    req = repo.get_for_owner("dingtalk:alice", r1["request_id"])
    assert len(req["request"]["trace_dirs"]) == 2


def test_invoke_structured_model_scales_wall_limit_for_fallback_chain():
    import time
    import pytest
    from match.policy_evidence.config import RunConfig, invoke_structured_model
    from match.policy_evidence.contracts import PolicyEvidenceError

    class SlowModel:
        uses_network = False

        def __init__(self, max_requests: int, delay: float) -> None:
            self.max_requests_per_generate = max_requests
            self._delay = delay

        def generate(self, task, payload, schema, *, timeout_seconds):
            time.sleep(self._delay)
            return {"ok": True}

    cfg = RunConfig(
        provider_id="offline",
        model_id="test-model",
        prompt_version="v1",
        schema_version="s1",
        timeout_seconds=0.04,
        max_retries=0,
    )
    # 2-model fallback chain: 0.04 < 0.06 < 0.08 -> must succeed without discarding result
    parsed, meta = invoke_structured_model(SlowModel(2, 0.06), "t", {}, {}, cfg)
    assert parsed == {"ok": True}
    assert meta["attempts"] == 1

    # Single model: 0.06 > 0.04 -> must still raise MODEL_TIMEOUT
    with pytest.raises(PolicyEvidenceError) as exc_info:
        invoke_structured_model(SlowModel(1, 0.06), "t", {}, {}, cfg)
    assert exc_info.value.code == "MODEL_TIMEOUT"


def test_policy_timeout_seconds_floor_and_override(monkeypatch):
    from rn.resume_screening.decision.screening_v5 import _policy_timeout_seconds

    monkeypatch.delenv("RECRUITER_POLICY_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("RECRUITER_DECISION_TIMEOUT_SECONDS", "30")
    assert _policy_timeout_seconds() == 70.0

    monkeypatch.setenv("RECRUITER_DECISION_TIMEOUT_SECONDS", "90")
    assert _policy_timeout_seconds() == 90.0

    monkeypatch.setenv("RECRUITER_POLICY_TIMEOUT_SECONDS", "45")
    assert _policy_timeout_seconds() == 45.0


def test_cancel_and_delete_my_request_in_any_state(tmp_path: Path):
    llm = ScriptedLLM([
        # Create and screen request -> REVIEWING_CANDIDATES
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="start_screening", arguments={})]),
        AgentModelResponse(content="已开始评审"),
        # Cancel current request while reviewing
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="delete_my_request", arguments={"action": "cancel", "delete_current": True})]),
        AgentModelResponse(content="已取消当前工单。"),
    ])
    wf, repo, _, _, _ = _make_workflow(tmp_path, llm)
    r1 = wf.handle("dingtalk:alice", "筛HRSSC", "conv-cd")
    req_id = r1["request_id"]
    assert r1["state"] == "REVIEWING_CANDIDATES"

    r2 = wf.handle("dingtalk:alice", "取消当前工单", "conv-cd")
    assert r2["state"] == "CANCELLED"
    assert repo.get_for_owner("dingtalk:alice", req_id)["status"] == "CANCELLED"

    # Single active match by position_title -> delete hides from list_my_requests
    r3_llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c4", name="create_or_update_request", arguments={"position_title": "学科运营岗", "position_id": 2})]),
        AgentModelResponse(content="已建学科运营岗"),
        AgentModelResponse(tool_calls=[ToolCall(id="c5", name="delete_my_request", arguments={"action": "delete", "position_title": "学科运营"})]),
        AgentModelResponse(content="已删除学科运营岗工单"),
    ])
    wf2, _, _, _, _ = _make_workflow(tmp_path, r3_llm)
    r3 = wf2.handle("dingtalk:alice", "招学科运营", "conv-cd2")
    del_res = wf2.handle("dingtalk:alice", "删除学科运营工单", "conv-cd2")
    assert del_res["state"] == "DELETED"
    assert repo.get_for_owner("dingtalk:alice", r3["request_id"]) is None

    # Ambiguous same-title active requests -> must NOT guess
    a = repo.create("dingtalk:bob", {"status": "JD_READY", "fields": {"position_title": "HRSSC专员"}})
    b = repo.create("dingtalk:bob", {"status": "JD_READY", "fields": {"position_title": "HRSSC专员"}})
    amb_llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c6", name="delete_my_request", arguments={"action": "delete", "position_title": "HRSSC"})]),
        AgentModelResponse(content="有两条同名工单，请指定编号。"),
    ])
    wf3, _, _, _, _ = _make_workflow(tmp_path, amb_llm)
    wf3.handle("dingtalk:bob", "删除HRSSC工单", "conv-bob")
    tool_out = json.loads(amb_llm.calls[1][-1]["content"])
    assert tool_out["status"] == "AMBIGUOUS_DELETE_TARGET"
    returned_ids = {c["request_id"] for c in tool_out["candidates"]}
    assert returned_ids == {a["request_id"], b["request_id"]}


def test_display_candidate_name_hides_internal_intake_id():
    from rn.agent.renderer import display_candidate_name

    assert display_candidate_name({"name": "吴晓林", "candidate_id": "INTAKE-recruiterdev-88"}) == "吴晓林"
    assert display_candidate_name({"name": "", "candidate_id": "INTAKE-recruiterdev-105"}) == "匿名候选人（#105）"
    assert display_candidate_name({"name": None, "candidate_id": "INTAKE-recruiterdev-105"}) == "匿名候选人（#105）"
    assert display_candidate_name({"name": "INTAKE-recruiterdev-105", "candidate_id": "INTAKE-recruiterdev-105"}) == "匿名候选人（#105）"
    assert display_candidate_name({"name": "", "candidate_id": "CAND-NO-DIGITS"}) == "匿名候选人"


def test_browse_position_resumes_distribution_and_hr_allowlist(tmp_path: Path, monkeypatch):
    class BrowsableIntakeSource(FakeIntakeSource):
        def browse_position(self, position_id: int, *, months=6):
            assert position_id == 3
            return [
                {"candidate_id": "INTAKE-recruiterdev-105", "name": "", "degree": "本科", "total_work_years": 2.0, "current_position": "行政专员", "location": "杭州", "skills": ["Excel", "接待"], "raw_text": "手机13800138000，负责前台接待"},
                {"candidate_id": "INTAKE-recruiterdev-106", "name": "张三", "degree": "大专", "total_work_years": 4.0, "current_position": "行政前台", "location": "杭州", "skills": ["Excel", "采购"], "raw_text": "负责行政采购与考勤"},
                {"candidate_id": "INTAKE-recruiterdev-107", "name": "李四", "degree": "本科", "total_work_years": 6.0, "current_position": "行政主管", "location": "上海", "skills": ["制度建设"], "raw_text": "负责行政制度建设"},
            ]

    db_path = tmp_path / "requests.sqlite3"
    repo = HiringRequestRepository(db_path)
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="browse_position_resumes", arguments={"position_title": "行政前台", "limit": 2})]),
        AgentModelResponse(content="共3人，本科2人。"),
    ])
    wf = RecruiterAgentWorkflow(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=FakeScreeningService(tmp_path / "traces"),
        llm_client=llm,
        memory_store=ConversationMemoryStore(db_path),
        intake_source=BrowsableIntakeSource(_make_positions()),
    )
    monkeypatch.delenv("RECRUITER_HR_ROLE_OWNERS", raising=False)
    wf.handle("dingtalk:hr1", "先看看行政前台的简历", "conv-b1")
    out = json.loads(llm.calls[1][-1]["content"])
    assert out["distribution"]["total_count"] == 3
    assert out["distribution"]["degree_distribution"]["本科"] == 2
    assert out["has_more"] is True
    assert out["previews"][0]["name"] == "匿名候选人（#105）"
    assert "13800138000" not in json.dumps(out, ensure_ascii=False)

    # Allowlist blocks unauthorized user
    monkeypatch.setenv("RECRUITER_HR_ROLE_OWNERS", "hr_only")
    llm_deny = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="browse_position_resumes", arguments={"position_title": "行政前台"})]),
        AgentModelResponse(content="无权限。"),
    ])
    wf_deny = RecruiterAgentWorkflow(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=FakeScreeningService(tmp_path / "traces"),
        llm_client=llm_deny,
        memory_store=ConversationMemoryStore(db_path),
        intake_source=BrowsableIntakeSource(_make_positions()),
    )
    wf_deny.handle("dingtalk:regular_user", "看看行政前台简历", "conv-b2")
    assert json.loads(llm_deny.calls[1][-1]["content"])["error"] == "HR_ROLE_REQUIRED"


def test_temp_policy_build_adjust_export_and_rejected_audit(tmp_path: Path, monkeypatch):
    from rn.agent import temp_policy as tp

    monkeypatch.delenv("RECRUITER_HR_ROLE_OWNERS", raising=False)
    monkeypatch.setattr(tp, "DEFAULT_EXPORT_ROOT", tmp_path / "exports")

    def fake_build(jd_text, *, position_title, owner_staff_id, model):
        snap = {
            "schema_version": "match-policy/2.0",
            "policy_id": "POL-TMP001",
            "role_id": "ROLE-TMP001",
            "role_name": position_title,
            "version": 1,
            "state": "frozen",
            "criteria": [
                {"criterion_id": "C-EDU", "name": "本科及以上学历", "level": "must"},
                {"criterion_id": "C-YRS", "name": "3年行政经验", "level": "must"},
                {"criterion_id": "C-COM", "name": "沟通协调", "level": "preferred"},
            ],
            "hard_filter_ids": ["C-EDU", "C-YRS"],
            "red_line_ids": [],
            "groups": [],
            "snapshot_sha256": "0" * 64,
        }
        return {"snapshot": snap, "issues": [], "summary": tp.sanitize_policy_summary(snap)}

    monkeypatch.setattr("rn.agent.tools._build_temp_policy", fake_build)

    # Also test rejected candidates audit
    run_dir = tmp_path / "rej-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "decision_snapshot.json").write_text(json.dumps({
        "rejected_candidates": [
            {
                "candidate_id": "INTAKE-recruiterdev-109",
                "name": "",
                "fail_reasons": [{"criterion": "本科及以上学历", "evidence": "大专"}],
                "veto_items": [],
            }
        ]
    }, ensure_ascii=False), encoding="utf-8")

    db_path = tmp_path / "requests.sqlite3"
    repo = HiringRequestRepository(db_path)
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="build_temp_policy_from_jd", arguments={"jd_text": "本科及以上，3年行政经验，沟通协调", "position_title": "行政前台", "position_id": 3})]),
        AgentModelResponse(content="已生成临时标准"),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="adjust_temp_policy", arguments={"operations": [
            {"op": "set_bonus", "criterion": "3年行政经验"},
            {"op": "add", "criterion": "熟悉钉钉审批", "level": "hard"},
        ]})]),
        AgentModelResponse(content="已调整"),
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="export_temp_policy_for_review", arguments={})]),
        AgentModelResponse(content="已导出"),
        AgentModelResponse(tool_calls=[ToolCall(id="c4", name="list_rejected_candidates", arguments={})]),
        AgentModelResponse(content="已查淘汰原因"),
    ])
    wf = RecruiterAgentWorkflow(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=FakeScreeningService(tmp_path / "traces"),
        llm_client=llm,
        memory_store=ConversationMemoryStore(db_path),
        intake_source=FakeIntakeSource(_make_positions()),
        policy_builder_model=object(),
    )

    r1 = wf.handle("dingtalk:hr1", "按这段JD生成临时标准", "conv-tp")
    req_id = r1["request_id"]
    assert "确认标准并开始筛选" in r1["message"]
    proposal = repo.get_for_owner("dingtalk:hr1", req_id)["request"]["temp_policy_snapshot"]
    assert proposal["state"] == "draft" and not proposal.get("approval")
    assert all(c["review_status"] == "pending" for c in proposal["criteria"])
    out1 = json.loads(llm.calls[1][-1]["content"])
    assert out1["is_temp_policy"] is True
    assert set(out1["policy_summary"]["hard_requirements"]) == {"本科及以上学历", "3年行政经验"}

    wf.handle("dingtalk:hr1", "把3年行政经验改成加分项，新增硬门槛熟悉钉钉审批", "conv-tp")
    out2 = json.loads(llm.calls[3][-1]["content"])
    assert set(out2["policy_summary"]["hard_requirements"]) == {"本科及以上学历", "熟悉钉钉审批"}
    assert "3年行政经验" in out2["policy_summary"]["bonus_items"]

    wf.handle("dingtalk:hr1", "保存这套标准供审核", "conv-tp")
    out3 = json.loads(llm.calls[5][-1]["content"])
    assert out3["status"] == "EXPORTED_FOR_REVIEW"
    assert Path(out3["export_path"]).is_file()

    # Attach trace_dir and verify list_rejected_candidates
    repo.update_for_owner("dingtalk:hr1", req_id, trace_dir=str(run_dir))
    wf.handle("dingtalk:hr1", "被淘汰的人为什么没过？", "conv-tp")
    out4 = json.loads(llm.calls[7][-1]["content"])
    assert out4["rejected_count"] == 1
    assert out4["rejected_candidates"][0]["name"] == "匿名候选人（#109）"
    assert out4["rejected_candidates"][0]["fail_reasons"][0]["criterion"] == "本科及以上学历"


def test_fetch_headers_batch_sets_and_resets_literal_budget():
    import imaplib
    from rn.resume_intake.mail_client import ImapClient

    seen_budgets: list[int] = []

    class FakeSession:
        def __init__(self, fail: bool = False) -> None:
            self.literal_budget = 0
            self.fail = fail

        def response(self, name: str):
            return (name, [None])

        def uid(self, cmd: str, *args):
            seen_budgets.append(self.literal_budget)
            if self.fail:
                raise imaplib.IMAP4.abort("boom")
            return ("OK", [(b"1 (UID 10 BODY[HEADER.FIELDS (FROM SUBJECT)] {20}", b"From: hr@example.com"), b")"])

    session = FakeSession()
    client = ImapClient(session, "INBOX")
    client._uidvalidity = 42
    headers = client.fetch_headers_batch(42, [10])
    assert seen_budgets == [16384]
    assert session.literal_budget == 0
    assert headers[10] == b"From: hr@example.com"

    # Budget is still reset to 0 when IMAP raises
    failing = FakeSession(fail=True)
    client2 = ImapClient(failing, "INBOX")
    client2._uidvalidity = 42
    try:
        client2.fetch_headers_batch(42, [10, 11])
    except Exception:
        pass
    assert failing.literal_budget == 0


def test_adjust_temp_policy_passes_real_policy_v2_validator():
    from match.policy_evidence.policy_v2 import validate_policy_v2_snapshot
    from rn.agent.temp_policy import adjust_temp_policy_snapshot

    reg = PolicyRegistry()
    base = reg.store.load_snapshot("POL-HRSSC-SPEC", version=1)
    first_name = base["criteria"][0]["name"]
    second_name = base["criteria"][1]["name"]
    updated, notes = adjust_temp_policy_snapshot(base, [
        {"op": "set_bonus", "criterion": first_name},
        {"op": "set_hard", "criterion": second_name},
        {"op": "add", "criterion": "熟悉钉钉审批流", "level": "hard"},
        {"op": "remove", "criterion": base["criteria"][-1]["name"]},
    ])
    validated = validate_policy_v2_snapshot(updated, verify_hash=True)
    assert validated["snapshot_sha256"] == updated["snapshot_sha256"]
    assert any("新增硬门槛" in n for n in notes)
    assert any("已移除" in n for n in notes)


def test_adjust_temp_policy_rotates_stale_intake_snapshot(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("RECRUITER_HR_ROLE_OWNERS", raising=False)
    reg = PolicyRegistry()
    base = reg.store.load_snapshot("POL-HRSSC-SPEC", version=1)
    db_path = tmp_path / "requests.sqlite3"
    repo = HiringRequestRepository(db_path)
    req = repo.create("dingtalk:hr1", {"status": "REVIEWING_CANDIDATES", "fields": {"position_title": "HRSSC专员"}})
    payload = dict(req["request"])
    payload["temp_policy_snapshot"] = base
    payload["intake_snapshot"] = {"key": "old-snap", "policy_sha256": base["snapshot_sha256"]}
    repo.update_for_owner("dingtalk:hr1", req["request_id"], request=payload, status="REVIEWING_CANDIDATES")

    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="adjust_temp_policy", arguments={"operations": [
            {"op": "add", "criterion": "熟悉社保补缴流程", "level": "bonus"},
        ]})]),
        AgentModelResponse(content="已调整"),
    ])
    wf = RecruiterAgentWorkflow(
        request_repo=repo,
        policy_registry=reg,
        screening_service=FakeScreeningService(tmp_path / "traces"),
        llm_client=llm,
        memory_store=ConversationMemoryStore(db_path),
        intake_source=FakeIntakeSource(_make_positions()),
    )
    wf.handle("dingtalk:hr1", "加个加分项：熟悉社保补缴流程", "conv-rot")
    after = repo.get_for_owner("dingtalk:hr1", req["request_id"])
    assert after["status"] == "JD_READY"
    assert "intake_snapshot" not in after["request"]
    assert after["request"]["intake_snapshot_history"][0]["key"] == "old-snap"


def test_clean_display_text_and_slim_card_with_contextual_hints():
    from rn.agent.renderer import clean_display_text, render_candidate_batch

    assert clean_display_text("申请补贴达 $100\\mathrm{W}+$ ，转化率 30\\%") == "申请补贴达 100W+ ，转化率 30%"
    assert clean_display_text("a\n\n  b") == "a b"

    req = {
        "position_title": "HRSSC专员",
        "request": {
            "screening_summary": {"evaluated_count": 10, "ready_count": 3, "needs_verification_count": 5, "reject_count": 2, "technical_failure_count": 0},
            "temp_policy_snapshot": {"policy_id": "POL-TMP"},
        },
    }
    batch = [{
        "candidate_id": "INTAKE-recruiterdev-99",
        "name": "张雨",
        "readiness": "needs_verification",
        "matched_tag_count": 3,
        "applicable_tag_count": 8,
        "matched_tag_names": ["人才政策", "人事咨询", "千人体量"],
        "recommendation_reasons": [
            "申请补贴达 $100\\mathrm{W}+$ ，并主导完成了全集团社保公积金年度核定与多省份税务申报优化工作",
        ],
        "needs_verification": [
            {"item": "日常SSC交付", "reason": "年限待核实"},
        ],
        "interview_focus": [
            # Duplicate of needs_verification -> must be deduplicated
            {"item": "日常SSC交付", "question_direction": "不要重复出现这条很长的定义"},
            {"item": "多省社保", "question_direction": "确认独立经手省份数量"},
            {"item": "数据分析", "question_direction": "确认常用报表工具"},
            {"item": "第四项应被截断", "question_direction": "不应该出现"},
        ],
    }]
    card = render_candidate_batch(req, batch, include_overview=True)
    assert "$100\\mathrm{W}+$" not in card
    assert "**面试重点：**" not in card
    assert "**推荐依据：**" not in card
    assert "本岗位评估标签" not in card
    assert "未通过的人为什么没过" in card
    assert "误杀" not in card
    assert "保存这套标准供审核" in card
    assert "通过理由（命中 3/8）：" in card


def test_fmt_duration_and_screening_in_progress_guard(tmp_path: Path):
    from rn.resume_screening.decision.screening_v5 import _fmt_duration

    assert _fmt_duration(12.2) == "12秒"
    assert _fmt_duration(60) == "1分钟"
    assert _fmt_duration(85) == "1分25秒"

    db_path = tmp_path / "requests.sqlite3"
    repo = HiringRequestRepository(db_path)
    req = repo.create("dingtalk:alice", {"status": "SCREENING", "fields": {"position_title": "HRSSC专员"}})
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="start_screening", arguments={"request_id": req["request_id"]})]),
        AgentModelResponse(content="正在评估中"),
    ])
    wf, _, _, _, screen = _make_workflow(tmp_path, llm)
    wf.toolkit.requests = repo
    wf.requests = repo
    wf.handle("dingtalk:alice", "好了吗？再筛一次", "conv-guard")
    out = json.loads(llm.calls[1][-1]["content"])
    assert out["status"] == "SCREENING_IN_PROGRESS"
    assert screen.seen_requests == []


def test_get_current_batch_preserves_screening_overview_in_same_turn(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="start_screening", arguments={})]),
        # Simulate LLM redundantly calling get_current_batch in the same turn
        AgentModelResponse(tool_calls=[ToolCall(id="c3", name="get_current_batch", arguments={})]),
        AgentModelResponse(content="筛选完成"),
    ])
    wf, _, _, _, _ = _make_workflow(tmp_path, llm)
    res = wf.handle("dingtalk:alice", "直接筛HRSSC", "conv-ov")
    assert "### 📊 HRSSC专员｜本轮筛选总览" in res["message"]
    assert "直接推荐 **2** 人" in res["message"]
    assert "待核实推荐 **2** 人" in res["message"]
    assert "硬门槛未通过 **1** 人" in res["message"]
    assert "[查看个人简历](https://dl.example.test/" in res["message"]


def test_renderer_three_state_overview_and_merged_interview_focus():
    from rn.agent.renderer import render_candidate_batch, render_screening_overview

    overview = render_screening_overview("检验技术员", {
        "evaluated_count": 5,
        "ready_count": 1,
        "needs_verification_count": 2,
        "reject_count": 2,
    })
    assert "直接推荐 **1** 人" in overview
    assert "待核实推荐 **2** 人" in overview
    assert "硬门槛未通过 **2** 人" in overview

    msg = render_candidate_batch(
        {"position_title": "检验技术员", "request": {}},
        [{
            "candidate_id": "C1",
            "name": "胡太开",
            "readiness": "needs_verification",
            "needs_verification": [
                {"item": "学历要求", "reason": "简历已满足，需查验相关证明材料"},
                {"item": "检验师证", "reason": "简历未提及"},
            ],
            "interview_focus": [
                {"item": "检验师证", "question_direction": "确认是否持证"},
                {"item": "二代测序经验", "question_direction": "核实建库独立操作深度"},
            ],
            "hard_check_summary": {"items": [{"name": "学历要求", "status": "pass"}]},
        }],
    )
    assert "**1. 胡太开**｜⚠️ 待核实推荐\n" in msg
    assert "可直接推荐" not in msg
    assert "通过（需确认）" not in msg
    assert "**待核实：**" not in msg
    assert "需查验相关证明材料" not in msg
    assert "**面试重点：**" not in msg
    assert "**推荐依据：**" not in msg

    from rn.agent.renderer import _merge_interview_focus
    merged = _merge_interview_focus(
        [
            {"item": "学历要求", "reason": "简历已满足，需查验相关证明材料"},
            {"item": "检验师证", "reason": "简历未提及"},
        ],
        [
            {"item": "检验师证", "question_direction": "确认是否持证"},
            {"item": "二代测序经验", "question_direction": "核实建库独立操作深度"},
        ],
        limit=3,
    )
    assert merged == ["① 检验师证（简历未提及）", "② 二代测序经验（核实建库独立操作深度）"]


def test_merged_interview_focus_prioritizes_extra_and_deduplicates():
    from rn.agent.renderer import _merge_interview_focus, render_candidate_batch
    from rn.hiring_workflow_v5 import _merged_interview_items

    verification = [
        {"item": "无违纪记录", "reason": "禁止情形无法从简历确认"},
        {"item": "SOP编写", "reason": "SOP编写需人工/电话确认"},
        {"item": "检验师证", "reason": "简历未提及"},
        {"item": "检验师证", "reason": "重复记录应被去重"},
        {"item": "能接受夜班", "reason": "本次招聘补充要求，需在沟通或面试中确认"},
    ]
    merged_agent = _merge_interview_focus(
        verification,
        [{"item": "沟通表达", "question_direction": "核实跨部门协作"}],
        limit=3,
    )
    assert merged_agent[0].startswith("① 能接受夜班（本次招聘补充要求")
    assert merged_agent[1].startswith("② SOP编写（SOP编写需人工/电话确认）")
    assert merged_agent[2].startswith("③ 检验师证（简历未提及）")

    msg = render_candidate_batch(
        {"position_title": "检验技术员", "request": {}},
        [{
            "candidate_id": "C1",
            "name": "胡太开",
            "needs_verification": verification,
            "interview_focus": [
                {"item": "沟通表达", "question_direction": "核实跨部门协作"},
            ],
        }],
    )
    assert "**面试重点：**" not in msg

    merged_v5 = _merged_interview_items(verification, [], limit=4)
    assert len(merged_v5) == 4
    assert merged_v5[0].startswith("① 能接受夜班")
    assert merged_v5[-1].startswith("④ 无违纪记录")


def test_get_candidate_evidence_omits_readiness_and_legacy_doc_notes(tmp_path: Path):
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[ToolCall(id="c1", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1})]),
        AgentModelResponse(tool_calls=[ToolCall(id="c2", name="start_screening", arguments={})]),
        AgentModelResponse(content="ok"),
    ])
    wf, repo, _, _, _ = _make_workflow(tmp_path, llm)
    wf.handle("dingtalk:alice", "直接筛HRSSC", "conv-ev-clean")
    reqs = repo.list_for_owner("dingtalk:alice")
    req_id = reqs[0]["request_id"]
    req = repo.get_for_owner("dingtalk:alice", req_id)
    ranking = list(req["ranking"])
    ranking[0]["needs_verification"] = [
        {"item": "学历要求", "reason": "简历已满足，需查验相关证明材料"},
        {"item": "社保经验", "reason": "简历未提及"},
    ]
    with repo._connect() as conn:
        conn.execute(
            "UPDATE recruitment_requests SET ranking_json=? WHERE request_id=?",
            (json.dumps(ranking, ensure_ascii=False), req_id),
        )

    out = wf.toolkit.execute(
        "get_candidate_evidence",
        {"candidate_refs": ["第1个"]},
        owner="dingtalk:alice",
        conversation_id="conv-ev-clean",
        side_effects={},
    )
    cand = out["candidates"][0]
    assert cand["readiness"] in {"ready", "needs_verification"}
    assert [x["item"] for x in cand["needs_verification"]] == ["社保经验"]


def test_download_links_prefer_notable_record_url_with_fallback(tmp_path: Path):
    from rn.notable_sync.record_links import NotableResumeLinkResolver

    class _FakeLinkClient:
        def list_sheets(self):
            return [{"id": "S_RES", "name": "简历表"}]

        def list_all_records(self, _sheet_id: str):
            return [{"id": "ROW_103", "fields": {"简历ID": "501", "候选人ID": "103"}}]

    llm = ScriptedLLM([AgentModelResponse(content="ok")])
    wf, _, _, _, _ = _make_workflow(tmp_path, llm)
    wf.toolkit.notable_links = NotableResumeLinkResolver(
        "base-demo",
        view_id="view-demo",
        client_factory=lambda: _FakeLinkClient(),
        refresh_cooldown_seconds=300.0,
    )
    links = wf.toolkit._download_links(
        {"request_id": "REQ-1"},
        [
            {"candidate_id": "INTAKE-recruiterdev-103"},
            {"candidate_id": "CAND-FALLBACK"},
        ],
    )
    assert links["INTAKE-recruiterdev-103"] == (
        "https://alidocs.dingtalk.com/notable/record?dentryUuid=base-demo&rowId=ROW_103&sheetId=S_RES&viewId=view-demo&ddtab=true#row=ROW_103"
    )
    assert links["CAND-FALLBACK"].startswith("https://dl.example.test/")


def test_renderer_lists_matched_tags_and_reasons_on_separate_lines():
    from rn.agent.renderer import render_candidate_batch

    msg = render_candidate_batch(
        {"position_title": "HRSSC专员", "request": {}},
        [{
            "candidate_id": "C1",
            "name": "吴晓林",
            "applicable_tag_count": 8,
            "matched_tag_count": 3,
            "matched_tag_names": [
                "日常SSC服务项目交付能力",
                "社保公积金、商业保险及福利管理",
                "人才政策了解与统筹运用",
            ],
            "recommendation_reasons": [
                "日常SSC服务项目交付能力：6年工作经验",
                "社保公积金、商业保险及福利管理：负责五家分公司核算",
                "人才政策了解与统筹运用：建立政策监测机制",
            ],
            "hard_check_summary": {"items": [{"name": "日常SSC服务项目交付能力", "status": "pass"}]},
        }],
    )
    assert "**推荐依据：**" not in msg
    assert "**面试重点：**" not in msg
    assert "**通过理由（命中 3/8）：**" in msg
    assert "6年工作经验" in msg
    assert "负责五家分公司核算" in msg
    assert "建立政策监测机制" in msg
    assert "；" in msg


def test_renderer_shows_all_tag_statuses_without_truncation():
    from rn.agent.renderer import render_candidate_batch

    tag_statuses = [
        {"name": "统筹医学诊断服务相关学科运营规划制定与全流程落地推进", "status": "matched", "evidence": "从0到1搭建覆盖15个病种和4家医院的慢病管理增长体系"},
        {"name": "判据2", "status": "partial"},
        {"name": "判据3", "status": "unknown"},
        {"name": "判据4", "status": "not_satisfied"},
        {"name": "开发学科领域专家及上下游合作资源并推动专项项目落地", "status": "matched", "evidence": "负责院方客户及关键科室沟通协同"},
        {"name": "判据6", "status": "unknown"},
        {"name": "设计学科专业推广活动及学术内容方案支撑业务转化", "status": "matched", "evidence": "组织5+场跨科室沟通会"},
        {"name": "监控学科运营核心业务数据指标并复盘迭代输出优化方案", "status": "matched", "evidence": "监控核心指标并复盘"},
        {"name": "维护学科合作渠道与核心专家关系保障业务稳定开展", "status": "matched", "evidence": "维护核心专家"},
        {"name": "判据10", "status": "unknown"},
    ]
    msg = render_candidate_batch(
        {
            "position_title": "学科运营岗",
            "request": {
                "screening_summary": {
                    "evaluated_count": 5,
                    "pass_count": 3,
                    "reject_count": 2,
                    "short_labels": {
                        "统筹医学诊断服务相关学科运营规划制定与全流程落地推进": "学科运营规划",
                    },
                },
            },
        },
        [{
            "candidate_id": "C1",
            "name": "巨小小",
            "applicable_tag_count": 10,
            "matched_tag_count": 5,
            "tag_statuses": tag_statuses,
        }],
        include_overview=True,
    )
    assert "本岗位评估标签" not in msg
    assert "**推荐依据：**" not in msg
    assert "**面试重点：**" not in msg
    assert "**通过理由（命中 5/10）：** 学科运营规划（从0到1搭建覆盖15个病种和…）；" in msg
    assert "等共 5 项。" in msg
    assert "判据2" not in msg
    assert "判据3" not in msg
    assert "判据4" not in msg


def test_label_condenser_llm_cache_and_rule_fallback():
    from rn.resume_screening.decision.label_condenser import condense_criterion_labels, fallback_short_label

    short_rule = fallback_short_label("统筹医学诊断服务相关学科运营规划制定与全流程落地推进", max_len=10)
    assert 4 <= len(short_rule) <= 10

    calls = {"count": 0}

    class _FakeModel:
        def generate(self, task, payload, schema, timeout_seconds=12.0):
            calls["count"] += 1
            return {
                "items": [
                    {"original": payload["criteria"][0], "short": "唯一短标签示例"},
                    {"original": payload["criteria"][1], "short": "这是一个超过十个字符长度的异常输出标签"},
                ]
            }

    names = ["用于测试模型凝练缓存的较长招聘评估判据条目甲", "用于测试模型超长回退规则的较长招聘评估判据条目乙", "用于测试十一字完整短语不截断的判据条目丙"]

    class _FakeModel2:
        def generate(self, task, payload, schema, timeout_seconds=12.0):
            calls["count"] += 1
            return {
                "items": [
                    {"original": payload["criteria"][0], "short": "唯一短标签示例"},
                    {"original": payload["criteria"][1], "short": "这是一个超过十二个字符长度的异常输出标签"},
                    {"original": payload["criteria"][2], "short": "临床需求调研落地方案"},
                ]
            }

    calls["count"] = 0
    first = condense_criterion_labels(names, model=_FakeModel2(), max_len=10)
    second = condense_criterion_labels(names, model=_FakeModel2(), max_len=10)
    assert calls["count"] == 1
    assert first == second
    assert first[names[0]] == "唯一短标签示例"
    assert len(first[names[1]]) <= 10
    assert first[names[2]] == "临床需求调研落地方案"

    from rn.agent.renderer import _clip_quote

    assert _clip_quote("- 工作内容：负责云南省临检体外诊断产品推广", max_len=15) == "负责云南省临检体外诊断产品推广"
    assert _clip_quote("工作：操盘云贵核心疾病线", max_len=15) == "操盘云贵核心疾病线"
    assert _clip_quote("15个病种和4家医院的慢病管理", max_len=15) == "15个病种和4家医院的慢病管理"

    # All-short input skips LLM completely.
    short_names = ["短标签A", "短标签B"]
    assert condense_criterion_labels(short_names, model=_FakeModel(), max_len=10) == {"短标签A": "短标签A", "短标签B": "短标签B"}
    assert calls["count"] == 1

    # Exception falls back cleanly without raising.
    class _BrokenModel:
        def generate(self, *args, **kwargs):
            raise RuntimeError("boom")

    fb = condense_criterion_labels(["负责异常回退场景的长判据描述丙甲乙丁"], model=_BrokenModel(), max_len=10)
    assert 4 <= len(fb["负责异常回退场景的长判据描述丙甲乙丁"]) <= 10


def test_one_turn_selection_invalidated_before_delivery(tmp_path):
    from rn.resume_delivery import is_current_selection

    owner = "dingtalk:alice"
    for action in ("cancel", "delete", "change_position"):
        model = ScriptedLLM([
            AgentModelResponse(tool_calls=[
                ToolCall(id="a", name="create_or_update_request", arguments={"position_title": "HRSSC专员", "position_id": 1}),
                ToolCall(id="b", name="start_screening", arguments={}),
                ToolCall(id="c", name="select_candidate", arguments={"candidate_ref": "第1个"}),
            ]),
            AgentModelResponse(content="已选择"),
        ])
        workflow, repo, _, _, _ = _make_workflow(tmp_path / action, model)
        selected = workflow.handle(owner, "筛选并选第一位", "conversation")
        rid = selected["request_id"]
        delivery = selected["resume_delivery"]
        row = repo.get_for_owner(owner, rid)
        assert is_current_selection(row, delivery)
        assert not is_current_selection(repo.get_for_owner("dingtalk:bob", rid), delivery)
        assert not is_current_selection(row, {**delivery, "candidate_id": "CAND-2"})
        assert not is_current_selection(row, {**delivery, "snapshot_key": "expired"})

        calls = [ToolCall(id="d", name="redeliver_resume", arguments={"request_id": rid})]
        if action == "change_position":
            calls.append(ToolCall(id="e", name="create_or_update_request",
                                  arguments={"request_id": rid, "position_title": "岗位B", "position_id": 2}))
        else:
            calls.append(ToolCall(id="e", name="delete_my_request", arguments={"request_id": rid, "action": action}))
        workflow.llm = ScriptedLLM([AgentModelResponse(tool_calls=calls), AgentModelResponse(content="已处理")])
        result = workflow.handle(owner, "修改工单", "conversation")
        assert "resume_delivery" not in result
        assert "candidates" not in result
        assert not is_current_selection(repo.get_for_owner(owner, rid), delivery)


def test_temp_policy_requires_prior_turn_confirmation_of_same_snapshot(tmp_path):
    from rn.agent.temp_policy import pending_temp_policy

    owner = "dingtalk:alice"
    start = ToolCall(id="b", name="start_screening", arguments={})
    llm = ScriptedLLM([
        AgentModelResponse(tool_calls=[start]), AgentModelResponse(content="开始"),
        AgentModelResponse(tool_calls=[start]), AgentModelResponse(content="筛选中"),
    ])
    workflow, repo, _, _, _ = _make_workflow(tmp_path, llm)
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员", "position_id": 1}})
    rid = row["request_id"]
    payload = row["request"]
    payload["temp_policy_snapshot"] = pending_temp_policy({
        "criteria": [{"criterion_id": "C1", "name": "技能", "definition": "掌握Python"}],
        "hard_filter_ids": ["C1"],
    })
    repo.update_for_owner(owner, rid, request=payload, status="JD_READY")
    preview = workflow.handle(owner, "直接筛", "conv")
    assert "掌握Python" in preview["message"] and "确认标准并开始筛选" in preview["message"]
    assert "candidates" not in preview
    assert repo.get_for_owner(owner, rid)["status"] == "JD_READY"
    confirmed = workflow.handle(owner, "确认标准并开始筛选", "conv")
    assert confirmed["candidates"]
    stored = repo.get_for_owner(owner, rid)["request"]
    assert stored["temp_policy_confirmed_hash"] == stored["temp_policy_snapshot"]["snapshot_sha256"]
    assert stored["temp_policy_snapshot"]["criteria"][0]["review_status"] == "approved"


def test_deterministic_fast_path_skips_llm_and_falls_back_on_complex_text(tmp_path: Path):
    llm = ScriptedLLM([])
    wf, repo, memory, delivery, _ = _make_workflow(tmp_path, llm)
    owner = "dingtalk:alice"
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员", "position_id": 1}})
    rid = row["request_id"]
    repo.update_for_owner(owner, rid, status="JD_READY")

    # Mismatched state ("第1个" during JD_READY) must fall back to LLM
    llm._responses.append(AgentModelResponse(content="请先开始筛选。"))
    fallback_state = wf.handle(owner, "第1个", "conv-fp")
    assert fallback_state["message"] == "请先开始筛选。"
    assert len(llm.calls) == 1

    # 1. Start screening fast-path -> 0 LLM calls
    r_start = wf.handle(owner, "开始筛选", "conv-fp")
    assert len(llm.calls) == 1
    assert len(r_start["candidates"]) == 3
    assert r_start["state"] == "REVIEWING_CANDIDATES"

    # Attach rejected candidate snapshot for rejected-review fast-path
    run_dir = tmp_path / "trace-fp"
    run_dir.mkdir()
    (run_dir / "decision_snapshot.json").write_text(
        json.dumps({
            "rejected_candidates": [
                {
                    "candidate_id": "CAND-99",
                    "name": "张三",
                    "fail_reasons": [{"criterion": "本科及以上学历", "reason": "大专学历"}],
                }
            ]
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    repo.update_for_owner(owner, rid, trace_dir=str(run_dir))

    # 2. Next batch fast-path -> 0 LLM calls
    r_next = wf.handle(owner, "换一批", "conv-fp")
    assert len(llm.calls) == 1
    assert len(r_next["candidates"]) == 1
    assert r_next["candidates"][0]["candidate_id"] == "CAND-4"

    # 3. Select candidate fast-path -> 0 LLM calls
    r_sel = wf.handle(owner, "选第1个", "conv-fp")
    assert len(llm.calls) == 1
    assert r_sel["state"] == "SELECTED"
    assert r_sel["resume_delivery"]["filename"] == "CAND-4.pdf"
    assert "补发简历" in r_sel["message"]

    # 4. Redeliver resume fast-path -> 0 LLM calls
    r_redel = wf.handle(owner, "补发简历", "conv-fp")
    assert len(llm.calls) == 1
    assert r_redel["resume_delivery"]["filename"] == "CAND-4.pdf"
    assert delivery.prepared == ["CAND-4", "CAND-4"]

    # 5. Rejected review fast-path -> 0 LLM calls
    r_rej = wf.handle(owner, "未通过的人为什么没过", "conv-fp")
    assert len(llm.calls) == 1
    assert "张三" in r_rej["message"] and "本科及以上学历" in r_rej["message"]

    # Complex / extra-condition text must still go through LLM
    llm._responses.append(AgentModelResponse(content="已按硕士偏好记录。"))
    r_complex = wf.handle(owner, "换一批，最好要硕士", "conv-fp")
    assert len(llm.calls) == 2
    assert r_complex["message"] == "已按硕士偏好记录。"

    # Memory still records fast-path turns
    turns = memory.recent_turns(owner, "conv-fp", limit=20)
    assert any(t["role"] == "user" and t["content"] == "换一批" for t in turns)
