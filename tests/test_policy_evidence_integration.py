"""Offline integration tests for Recruiter-Na v0.3 Policy Evidence engine."""
from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from match.policy_evidence import LocalJsonPolicyStore
from match.policy_evidence import cli as policy_cli
from match.policy_evidence.config import RunConfig
from match.policy_evidence.policy_v2 import validate_policy_v2_snapshot
from match.policy_evidence.recall_queries import generate_recall_queries, load_recall_queries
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
from rn.resume_screening.decision.vector_recall import DIMENSIONS, MODEL, build_vector_index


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
    assert not any(x["item"] == "证书原件" for x in decision["needs_verification"])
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

    # Trace artifacts written (default strict mode runs 2 verification passes)
    trace_dir = Path(res["trace_dir"])
    assert (trace_dir / "policy_snapshot.json").exists()
    report_path = trace_dir / "candidates" / "CAND-PASS" / "review_report.json"
    assert report_path.exists()
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["execution"]["verification_passes"] == 2
    assert len([r for r in model.requests if "医学检验技术" in r["segments"][0]["text"]]) == 2
    assert (trace_dir / "candidates" / "CAND-FAIL-MODEL" / "technical_failure.json").exists()

    # Dynamic card rendering
    rendered = _render_candidates(_request(), res["recommendations"])
    assert "李四" in rendered
    assert "学历要求✅" in rendered


def test_dual_pass_disagreement_downgrades_to_unknown_and_off_runs_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    resume = {
        "candidate_id": "CAND-SPLIT",
        "name": "赵六",
        "_mysql_uid": "103",
        "location": "杭州",
        "degree": "本科",
        "raw_text": "本科学历，医学检验技术专业，持有检验士资格证，期望工作地点杭州。",
    }
    call_num = 0

    def split_respond(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_num
        call_num += 1
        seg_id = payload["segments"][0]["source_id"]
        rows = []
        for idx, c in enumerate(payload["criteria"]):
            if c["prohibited_fact"]:
                rows.append({
                    "criterion_id": c["criterion_id"],
                    "criterion_result": "unknown",
                    "evidence_status": "none",
                    "evidence": [],
                    "reasoning_summary": "未提及",
                })
            elif idx == 0:
                # Pass 1 says satisfied, Pass 2 says not_satisfied -> must downgrade to unknown (not FAIL)
                rows.append({
                    "criterion_id": c["criterion_id"],
                    "criterion_result": "satisfied" if call_num == 1 else "not_satisfied",
                    "evidence_status": "confirmed",
                    "evidence": [{"source_id": seg_id, "quote": "本科学历，医学检验技术专业"}],
                    "reasoning_summary": "两次核验分歧测试",
                })
            else:
                rows.append({
                    "criterion_id": c["criterion_id"],
                    "criterion_result": "satisfied",
                    "evidence_status": "confirmed",
                    "evidence": [{"source_id": seg_id, "quote": "本科学历，医学检验技术专业"}],
                    "reasoning_summary": "一致满足",
                })
        return {"assessments": rows}

    model_strict = _MockPolicyModel(split_respond)
    service_strict = HiringDecisionScreeningService(
        resume_repo=_FakeResumeRepo([resume]),
        profile_repo=_FakeProfileRepo(),
        jd_repo=_FakeJDRepo(),
        policy_model=model_strict,
        run_root=tmp_path / "runs_strict",
    )
    res_strict = service_strict.screen_request(_request())
    assert res_strict["pass_count"] == 1
    assert res_strict["reject_count"] == 0
    assert len(model_strict.requests) == 2
    assert res_strict["recommendations"][0]["readiness"] == "needs_verification"

    monkeypatch.setenv("RECRUITER_DECISION_CONSISTENCY", "off")
    call_num = 0
    model_off = _MockPolicyModel(split_respond)
    service_off = HiringDecisionScreeningService(
        resume_repo=_FakeResumeRepo([resume]),
        profile_repo=_FakeProfileRepo(),
        jd_repo=_FakeJDRepo(),
        policy_model=model_off,
        run_root=tmp_path / "runs_off",
    )
    res_off = service_off.screen_request(_request())
    assert len(model_off.requests) == 1
    saved_off = json.loads((Path(res_off["trace_dir"]) / "candidates" / "CAND-SPLIT" / "review_report.json").read_text(encoding="utf-8"))
    assert saved_off["execution"]["verification_passes"] == 1


@pytest.mark.parametrize("repair", ["valid", "invalid", "none", "ambiguous"])
def test_dual_pass_rechecks_only_unlocatable_quotes(monkeypatch, tmp_path, repair):
    monkeypatch.setenv("RECRUITER_DECISION_CONSISTENCY", "strict")
    text = "本科学历，医学检验技术专业，持有检验士资格证。"
    if repair == "ambiguous":
        text += "毕业后在医院检验科工作并参加质量管理与培训，学历登记为本科学历。"
    invented_quote = "临床检验专业硕士"
    targets = []

    def respond(payload):
        source_id = payload["segments"][0]["source_id"]
        criteria = payload["criteria"]
        targets.append([row["criterion_id"] for row in criteria])
        rows = []
        for criterion in criteria:
            cid = criterion["criterion_id"]
            quote = None
            if cid == targets[0][0]:
                if repair == "ambiguous":
                    if len(targets) == 3:
                        issue = payload["quote_recheck"][0]["issues"][0]
                        assert issue["source_id"] == source_id
                        assert issue["error_codes"] == ["QUOTE_AMBIGUOUS"]
                        assert len(issue["unique_excerpts"]) == 2
                        quote = issue["unique_excerpts"][0]
                    else:
                        quote = "本科学历" if len(targets) == 1 else "本科学历，医学检验技术专业"
                elif len(targets) == 1 or (len(targets) == 3 and repair == "invalid"):
                    quote = invented_quote
                elif len(targets) != 3 or repair == "valid":
                    quote = "本科学历"
            rows.append({
                "criterion_id": cid,
                "criterion_result": "satisfied" if quote else "unknown",
                "evidence_status": "confirmed" if quote else "none",
                "evidence": [{"source_id": source_id, "quote": quote}] if quote else [],
                "reasoning_summary": "",
            })
        return {"assessments": rows}

    service = HiringDecisionScreeningService(
        resume_repo=_FakeResumeRepo([{"candidate_id": "CAND-QUOTE", "raw_text": text}]),
        profile_repo=_FakeProfileRepo(), jd_repo=_FakeJDRepo(),
        policy_model=_MockPolicyModel(respond), run_root=tmp_path / "runs",
    )
    result = service.screen_request(_request())
    path = Path(result["trace_dir"]) / "candidates" / "CAND-QUOTE" / "review_report.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    assert targets[0] == targets[1]
    assert targets[2:] == [[targets[0][0]]]
    assert report["execution"]["verification_passes_completed"] == 2
    assert report["execution"]["retries"] == 1
    row = next(a for a in report["assessments"] if a["criterion_id"] == targets[0][0])
    if repair in ("valid", "ambiguous"):
        assert row["criterion_result"] == "satisfied"
        assert "本科学历" in row["evidence"][0]["source_ref"]["quote"]
        assert not row["error_codes"]
    else:
        assert row["criterion_result"] == "unknown"
        assert row["error_codes"] == ["QUOTE_INVALID"]


def test_maxp_recall_supplements_by_mysql_id_and_preserves_double_verification(tmp_path, monkeypatch):
    rows = [
        {"_mysql_uid": 11, "resume_id": "CV-11", "name": "张某", "location": "杭州",
         "raw_text": "张某\n工作经历\n负责临床样本检测和检验设备操作。"},
        {"_mysql_uid": 12, "resume_id": "CV-12", "name": "", "location": "杭州",
         "raw_text": "工作经历\n按标准流程操作检验仪器和执行室内质量控制。"},
        {"_mysql_uid": 13, "resume_id": "CV-13", "name": "", "location": "杭州",
         "raw_text": "工作经历\n负责检验试剂耗材管理。"},
        {"_mysql_uid": 14, "resume_id": "CV-14", "name": "", "location": "杭州",
         "raw_text": "工作经历\n在检验科负责库存效期检查和设备维护。"},
    ]

    class Transport:
        def post(self, path, payload, timeout_seconds):
            assert path == "embeddings"
            assert payload["model"] == MODEL and payload["dimensions"] == DIMENSIONS
            assert all("张某" not in text for text in payload["input"])
            vector = [1] + [0] * (DIMENSIONS - 1)
            return {"model": MODEL, "data": [
                {"index": index, "embedding": vector} for index in range(len(payload["input"]))
            ]}

    class ResumeRepo(_FakeResumeRepo):
        queries = []

        def search_candidates(self, query="", limit=50):
            self.queries.append(query)
            return [rows[0], rows[3]]

        def get_candidates_by_mysql_ids(self, ids):
            self.id_queries.append(ids)
            return [
                ({**row, "raw_text": "已更新的简历内容"} if row["_mysql_uid"] == 13 else row)
                for row in reversed(rows) if row["_mysql_uid"] in ids
            ]

    registry = PolicyRegistry()
    request = _request()
    profile_repo = _FakeProfileRepo()
    _, policy = registry.resolve(request, profile_repo.get("PROFILE-412167F2937C"))
    index = build_vector_index(rows[:3], [policy], transport=Transport())
    path = tmp_path / "vector-recall.json"
    path.write_text(json.dumps(index), encoding="utf-8")
    monkeypatch.setenv("RECRUITER_VECTOR_RECALL_INDEX", str(path))
    monkeypatch.setenv("RECRUITER_RECALL_QUERY_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("RECRUITER_DECISION_CONSISTENCY", "strict")
    monkeypatch.setenv("RECRUITER_DECISION_WORKERS", "1")
    monkeypatch.setenv("RECRUITER_SCREEN_KEYWORD_SLOTS", "1")
    model = _MockPolicyModel(lambda payload: {"assessments": [
        {"criterion_id": criterion["criterion_id"], "criterion_result": "unknown", "evidence_status": "none",
         "evidence": [], "reasoning_summary": "未提及"} for criterion in payload["criteria"]
    ]})
    repo = ResumeRepo(rows)
    repo.id_queries = []
    service = HiringDecisionScreeningService(
        resume_repo=repo, profile_repo=profile_repo, jd_repo=_FakeJDRepo(),
        policy_registry=registry, policy_model=model, run_root=tmp_path / "runs", pool_limit=3,
    )
    result = service.screen_request(request)
    assert result["attempted_candidate_ids"] == ["CV-11", "CV-12", "CV-14"]
    assert repo.id_queries == [[11, 12, 13], [11, 12, 14]]
    assert result["technical_failure_count"] == 0
    assert len(model.requests) == 6
    trace = Path(result["trace_dir"])
    assert json.loads((trace / "data_sources.json").read_text(encoding="utf-8"))["recall"] == {
        "mode": "maxp_with_keyword_supplement", "keyword_candidates": 2, "vector_candidates": 2,
        "keyword_slots": 1, "keyword_supplements": 1, "unique_candidates": 3,
    }
    for cid in result["attempted_candidate_ids"]:
        report = json.loads((trace / "candidates" / cid / "review_report.json").read_text(encoding="utf-8"))
        assert report["execution"]["verification_passes_completed"] == 2

    path.write_text(json.dumps({**index, "rankings": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="VECTOR_RECALL_INDEX_POLICY_MISMATCH"):
        service.screen_request(request)
    assert len(model.requests) == 6

    config = RunConfig(provider_id="mock", model_id="mock-b3", text_authorized=True)
    generator = _MockPolicyModel(lambda payload: {
        "keyword_queries": ["样本检测", "室内质控", "病理技术 免疫组化"],
    })
    generated, reused = generate_recall_queries(policy, generator, config)
    assert not reused and len(generator.requests) == 1
    assert generated["keyword_queries"] == ["样本检测", "室内质控"]
    assert generate_recall_queries(policy, generator, config) == (generated, True)
    assert len(generator.requests) == 1
    assert load_recall_queries({**policy, "role_name": "其他岗位"}) is None

    path.write_text(json.dumps(index), encoding="utf-8")
    repo.queries.clear()
    result = service.screen_request(request)
    assert result["attempted_candidate_ids"] == ["CV-11", "CV-12", "CV-14"]
    trace = Path(result["trace_dir"])
    assert json.loads((trace / "data_sources.json").read_text(encoding="utf-8"))["recall"]["query_source"] == (
        "automatic_cache"
    )
    assert "样本检测" in repo.queries and "医学检验" not in repo.queries
    assert len(model.requests) == 12 and len(generator.requests) == 1
    repo.queries.clear()
    vector_only = HiringDecisionScreeningService(
        resume_repo=repo, profile_repo=profile_repo, jd_repo=_FakeJDRepo(),
        policy_registry=registry, policy_model=model, run_root=tmp_path / "runs", pool_limit=3, keyword_slots=0,
    )
    assert vector_only.screen_request(request)["attempted_candidate_ids"] == ["CV-11", "CV-12"]
    assert not repo.queries


def test_index_embeds_whole_jd_and_uses_best_structural_chunk():
    jd = "负责医院检验科样本检测和质控。"
    policy = {"snapshot_sha256": "test", "sources": [
        {"kind": "jd", "content": jd}, {"kind": "profile", "content": "画像文本"},
    ]}

    class Transport:
        def post(self, path, payload, timeout_seconds):
            texts = payload["input"]
            assert texts.count(jd) == 1 and "画像文本" not in texts
            work, = (text for text in texts if "临床样本处理" in text)
            assert "2021.01" in work and "日常设备质控" in work
            assert "2018.01" not in work and "一般文档整理" not in work
            return {"model": MODEL, "data": [
                {"index": i, "embedding": ([1, 0] if text in (work, jd) else [0, 1]) + [0] * (DIMENSIONS - 2)}
                for i, text in enumerate(texts)
            ]}

    rows = [
        {"_mysql_uid": 1, "name": "", "raw_text": "工作经历\n负责非检验方向的行政记录维护。"},
        {"_mysql_uid": 2, "name": "", "raw_text": (
            "工作经历\n2021.01–2024.01  检验技术员\n负责临床样本处理。\n负责日常设备质控。"
            "\n2018.01–2020.12  行政助理\n负责一般文档整理。"
        )},
    ]
    index = build_vector_index(rows, [policy], transport=Transport())
    assert list(index["rankings"].values()) == [[2, 1]]


@pytest.mark.parametrize("valid_queries", [True, False])
def test_online_policy_draft_generates_recall_cache_without_blocking_draft(
    tmp_path, monkeypatch, capsys, valid_queries,
):
    monkeypatch.setenv("RECRUITER_RECALL_QUERY_CACHE", str(tmp_path / "cache"))
    jd = tmp_path / "jd.txt"
    jd.write_text("临床检验员需要样本检测和室内质控经验。", encoding="utf-8")
    draft_path = tmp_path / "draft.json"
    draft = {
        "draft_id": "DRF-TEST", "draft_sha256": "test", "policy_id": "POL-TEST",
        "role_name": "临床检验员", "state": "pending_review",
        "sources": [{"kind": "jd", "content": jd.read_text(encoding="utf-8")}],
        "proposed_criteria": [], "proposed_groups": [], "issues": [],
    }
    model = _MockPolicyModel(lambda _: {
        "keyword_queries": ["样本检测", "室内质控"] if valid_queries else ["工作", "经验"],
    })
    monkeypatch.setattr(policy_cli, "_resolve_model", lambda _: (model, "mock", "mock-b3"))
    monkeypatch.setattr(policy_cli, "export_v2_review", lambda *args, **kwargs: {"markdown": "", "excel": ""})

    def prepare(*args, artifact_dir, **kwargs):
        artifact_dir.mkdir()
        for filename in ("jd_ir.json", "validation.json"):
            (artifact_dir / filename).write_text("{}", encoding="utf-8")
        return draft

    monkeypatch.setattr(policy_cli, "prepare_policy_draft", prepare)
    args = Namespace(out=str(draft_path), schema_version="2.0", jd_json=None, jd=str(jd), profile=None,
                     full_policy=False, role_id="ROLE-TEST", role_name="临床检验员", policy_id="POL-TEST",
                     profile_id=None, department=None, base_version=None, temperature=0.0,
                     timeout_seconds=30, max_input_chars=20000, max_output_tokens=None,
                     allow_network=True, text_authorized=True)
    assert policy_cli._cmd_draft(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["recall_queries"]["state"] == ("ready" if valid_queries else "fallback")
    assert len(model.requests) == 1
    assert json.loads(draft_path.read_text(encoding="utf-8")) == draft
    assert (load_recall_queries(draft) is not None) == valid_queries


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


def test_non_hard_qualification_and_other_included_in_tag_statuses():
    snapshot = {
        "policy_id": "POL-QUAL-TAGS",
        "version": 1,
        "hard_filter_ids": ["H1"],
        "red_line_ids": [],
        "groups": [],
        "criteria": [
            {"criterion_id": "H1", "name": "本科及以上学历", "dimension": "qualification", "level": "must", "verification_methods": ["resume", "document"], "group_id": None, "definition": "本科"},
            {"criterion_id": "Q_PREF", "name": "医药相关专业优先", "dimension": "qualification", "level": "preferred", "verification_methods": ["resume"], "group_id": None, "definition": "医药相关"},
            {"criterion_id": "O_MUST", "name": "实习地点：杭州", "dimension": "other", "level": "must", "verification_methods": ["resume", "interview"], "group_id": None, "definition": "杭州"},
            {"criterion_id": "C_MUST", "name": "数据分析", "dimension": "capability", "level": "must", "verification_methods": ["resume"], "group_id": None, "definition": "分析"},
            {"criterion_id": "T_MUST", "name": "沟通能力", "dimension": "trait", "level": "must", "verification_methods": ["interview"], "group_id": None, "definition": "沟通"},
        ],
    }
    report = {
        "status": "complete",
        "assessments": [
            {"criterion_id": "H1", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "本科"}}]},
            {"criterion_id": "Q_PREF", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "医学检验专业"}}]},
            {"criterion_id": "O_MUST", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "杭州"}}]},
            {"criterion_id": "C_MUST", "criterion_result": "satisfied", "evidence_status": "confirmed", "channel_status": {"resume": "processed"}, "evidence": [{"source_ref": {"quote": "数据分析"}}]},
            {"criterion_id": "T_MUST", "criterion_result": "unknown", "evidence_status": "none", "channel_status": {"interview": "pending"}, "evidence": []},
        ],
    }
    decision = decide_from_policy_report(snapshot, report, {"candidate_id": "C-1", "name": "甲"}, request={"request_id": "REQ-Q", "request": {"fields": {}}})
    tag_names = [t["name"] for t in decision["tag_statuses"]]
    assert "本科及以上学历" not in tag_names
    assert "医药相关专业优先" in tag_names
    assert "实习地点：杭州" in tag_names
    assert "数据分析" in tag_names
    assert "沟通能力" not in tag_names
    assert decision["confirmed_core_capability_count"] == 2  # O_MUST + C_MUST, Q_PREF excluded
