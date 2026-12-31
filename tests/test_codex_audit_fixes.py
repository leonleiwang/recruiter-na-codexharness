"""Regression tests for the 9 Codex-audit bug fixes."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

if "pymysql" not in sys.modules:
    stub = types.ModuleType("pymysql")
    stub.cursors = types.SimpleNamespace(DictCursor=object)
    sys.modules["pymysql"] = stub

from match.policy_evidence.redactor import redact_text
from rn.agent.temp_policy import adjust_temp_policy_snapshot
from rn.agent.tools import RecruiterToolKit
from rn.hiring_requests import HiringRequestRepository
from rn.resume_intake.db.facts import month_number
from rn.resume_intake.processing import extract_name_from_metadata
from rn.resume_screening.decision.policy_registry import PolicyRegistry


def _make_toolkit(tmp_path: Path, screening=None) -> tuple[RecruiterToolKit, HiringRequestRepository]:
    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    tk = RecruiterToolKit(
        request_repo=repo,
        policy_registry=PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "reg.json"),
        screening_service=screening or object(),
    )
    return tk, repo


def test_bug1_rescreen_from_waiting_passes_refresh_flag(tmp_path: Path) -> None:
    captured: list[dict] = []

    class _FakeScreening:
        def screen_request(self, req: dict) -> dict:
            captured.append(dict(req))
            return {"recommendations": [], "reject_count": 0, "evaluated_count": 0, "pass_count": 0}

    tk, repo = _make_toolkit(tmp_path, screening=_FakeScreening())
    created = repo.create(
        "dingtalk:alice",
        {"position_title": "检验技术员", "fields": {"position_title": "检验技术员", "position_id": 1}},
    )
    req_id = created["request_id"]
    repo.update_for_owner("dingtalk:alice", req_id, status="WAITING_HR_SOURCING")

    tk._start_screening(owner="dingtalk:alice", side_effects={}, request_id=req_id)
    assert len(captured) == 1
    assert captured[0].get("_refresh_intake_snapshot") is True


def test_bug2_changing_position_or_window_clears_intake_snapshot(tmp_path: Path) -> None:
    tk, repo = _make_toolkit(tmp_path)
    created = repo.create(
        "dingtalk:alice",
        {"fields": {"position_title": "岗位A", "position_id": 1, "resume_window_months": 6}},
    )
    req_id = created["request_id"]
    payload = dict(created["request"])
    payload["intake_snapshot"] = {"key": "old-key", "position_id": "1"}
    payload["temp_policy_snapshot"] = {"policy_id": "POL-TMP-A"}
    payload["pending_evaluations"] = [{"candidate_id": "C1"}]
    payload["screening_summary"] = {"evaluated_count": 1, "pass_count": 1}
    repo.update_for_owner("dingtalk:alice", req_id, request=payload, status="WAITING_HR_SOURCING")
    repo.set_ranking_for_owner(
        "dingtalk:alice",
        req_id,
        [{"candidate_id": "C1", "name": "岗位A候选人", "decision": "pass"}],
        resume_count=1,
    )
    repo.next_batch("dingtalk:alice", req_id, 1)

    res = tk._create_or_update_request(
        owner="dingtalk:alice",
        conversation_id="c1",
        side_effects={},
        position_title="岗位B",
        position_id=2,
        resume_window_months="all",
        request_id=req_id,
    )
    assert res["status"] == "JD_READY"
    updated = repo.get_for_owner("dingtalk:alice", req_id)
    assert updated is not None
    assert "intake_snapshot" not in updated["request"]
    assert "temp_policy_snapshot" not in updated["request"]
    assert "pending_evaluations" not in updated["request"]
    assert "screening_summary" not in updated["request"]
    assert updated["ranking"] == []
    assert updated["recommended_candidate_ids"] == []
    assert updated["request"]["intake_snapshot_history"] == [{"key": "old-key", "position_id": "1"}]

    # Updating title only without position_id clears stale position_id.
    tk._create_or_update_request(
        owner="dingtalk:alice",
        conversation_id="c1",
        side_effects={},
        position_title="岗位C",
        request_id=req_id,
    )
    updated2 = repo.get_for_owner("dingtalk:alice", req_id)
    assert updated2 is not None
    assert "position_id" not in updated2["request"]["fields"]


def test_bug3_notable_link_does_not_fall_back_to_other_resume_when_resume_id_present() -> None:
    from rn.notable_sync.record_links import NotableResumeLinkResolver

    class _FakeLinkClient:
        def list_sheets(self):
            return [{"id": "S_RES", "name": "简历表"}]

        def list_all_records(self, _sheet_id: str):
            return [{"id": "ROW_20", "fields": {"简历ID": "20", "候选人ID": "1"}}]

    resolver = NotableResumeLinkResolver(
        "base-demo",
        client_factory=lambda: _FakeLinkClient(),
        refresh_cooldown_seconds=300.0,
    )
    # resume_id=10 missing in Notable must return None (NOT ROW_20).
    assert resolver.url_for({"candidate_id": "INTAKE-recruiterdev-1", "resume_id": "10"}) is None
    assert resolver.url_for({"candidate_id": "INTAKE-recruiterdev-1", "resume_id": "20"}) is not None
    # Legacy snapshot without resume_id still falls back by candidate_id.
    assert resolver.url_for({"candidate_id": "INTAKE-recruiterdev-1"}) is not None


def test_bug4_month_number_supports_chinese_dot_and_slash_dates() -> None:
    expected = 2021 * 12 + 3
    assert month_number("2021-03") == expected
    assert month_number("2021-3") == expected
    assert month_number("2021.03") == expected
    assert month_number("2021/03/15") == expected
    assert month_number("2021年3月") == expected
    assert month_number("2021年03月15日") == expected
    assert month_number("2021-123") is None
    assert month_number("2021年13月") is None
    assert month_number("invalid") is None


def test_bug6_temp_policy_blocks_sensitive_criteria_and_redactor_masks_them() -> None:
    snap = {
        "policy_id": "POL-TMP",
        "sources": [],
        "criteria": [
            {"criterion_id": "C1", "name": "年龄要求", "definition": "35岁以下", "level": "must"},
        ],
        "hard_filter_ids": [],
        "red_line_ids": [],
        "groups": [],
    }
    updated, notes = adjust_temp_policy_snapshot(
        snap,
        [
            {"op": "add", "criterion": "仅限男性", "level": "hard"},
            {"op": "add", "criterion": "限男", "level": "hard"},
            {"op": "add", "criterion": "已婚已育优先", "level": "bonus"},
            {"op": "set_hard", "criterion": "年龄要求"},
            {"op": "add", "criterion": "健康管理经验", "level": "must"},
            {"op": "add", "criterion": "Python经验", "level": "must"},
        ],
    )
    names = [c["name"] for c in updated["criteria"]]
    assert "仅限男性" not in names
    assert "限男" not in names
    assert "已婚已育优先" not in names
    assert "C1" not in updated["hard_filter_ids"]
    assert "健康管理经验" in names
    assert "Python经验" in names
    assert any("已拒绝" in n for n in notes)

    redacted = redact_text("候选人已婚已育，汉族，1992年5月出生，35岁，户口在南京，拥有5年检验经验。")["redacted_text"]
    assert "已婚已育" not in redacted
    assert "汉族" not in redacted
    assert "1992年5月出生" not in redacted
    assert "35岁" not in redacted
    assert "户口在南京" not in redacted
    assert "<MARITAL>" in redacted
    assert "<ETHNICITY>" in redacted
    assert "<BIRTH>" in redacted
    assert "<AGE>" in redacted
    assert "<ADDR>" in redacted
    assert "5年检验经验" in redacted


def test_bug7_failed_notable_promotion_keeps_pending_status(tmp_path: Path) -> None:
    from rn.notable_sync.policy_sync import PolicyNotableSyncEngine
    from rn.resume_screening.decision.policy_registry import PolicyRoute

    route = PolicyRoute(
        policy_id="POL-PEND",
        version=None,
        profile_ids=(),
        titles=("测试岗",),
        retrieval_queries=("测试",),
        status="pending_blocking_review",
        pending_draft_id="DRF-1",
    )

    class _FakeReg:
        def __init__(self) -> None:
            self.store_root = tmp_path
            self._r = route

        def reload(self) -> None:
            pass

        def routes(self, include_inactive: bool = False):
            return [self._r]

        def find_route_by_policy_id(self, pid: str, include_inactive: bool = False):
            return self._r if pid == self._r.policy_id else None

        def save_routes(self, routes: list) -> None:
            self._r = routes[0]

    class _FakeLifecycle:
        def load_pending_bundle(self, _pid: str, _did: str):
            return None

        def publish_pending_policy(self, *_args, **_kwargs):
            return {"status": "PUBLISH_FAILED"}

    class _FakeClient:
        def list_sheets(self):
            return [{"id": "S_POL", "name": "岗位Policy表"}]

        def list_fields(self, _sid: str):
            from rn.notable_sync.policy_sync import POLICY_SHEET_COLUMNS
            return [{"name": c, "type": "text"} for c in POLICY_SHEET_COLUMNS] + [{"name": "复核材料附件", "type": "attachment"}]

        def list_all_records(self, _sid: str):
            return [{"id": "R1", "fields": {"Policy ID": "POL-PEND", "审批状态": "已复核", "匹配别名": "测试岗"}}]

        def create_records(self, _sid: str, _recs: list) -> int:
            return 0

        def update_records(self, _sid: str, _recs: list) -> int:
            return 0

    reg = _FakeReg()
    engine = PolicyNotableSyncEngine(reg, _FakeClient(), lifecycle=_FakeLifecycle())
    outcome = engine.sync_once(direction="both")
    assert outcome["rejected_transitions"] == ["POL-PEND"]
    assert reg._r.status == "pending_blocking_review"


def test_bug9_city_names_not_extracted_as_person_name() -> None:
    assert extract_name_from_metadata(filename="南京-检验技术员.pdf") is None
    assert extract_name_from_metadata(filename="成都_市场经理.pdf") is None
    assert extract_name_from_metadata(filename="徐州-张三-简历.pdf") == "张三"
    assert extract_name_from_metadata(filename="珠海-张三-简历.pdf") == "张三"
    assert extract_name_from_metadata(filename="苏州-王明-产品经理.pdf") == "王明"


def test_bug10_cancelled_request_cannot_advance_next_batch(tmp_path: Path) -> None:
    tk, repo = _make_toolkit(tmp_path)
    created = repo.create("dingtalk:alice", {"fields": {"position_title": "测试岗"}})
    req_id = created["request_id"]
    repo.set_ranking_for_owner(
        "dingtalk:alice",
        req_id,
        [{"candidate_id": "C1", "name": "甲", "decision": "pass"}],
        resume_count=1,
    )
    repo.update_for_owner("dingtalk:alice", req_id, status="CANCELLED")

    assert repo.next_batch("dingtalk:alice", req_id, 3) == []
    res = tk._get_next_candidates(owner="dingtalk:alice", side_effects={}, request_id=req_id)
    assert res.get("error") == "REQUEST_CANCELLED"
    res_start = tk._start_screening(owner="dingtalk:alice", side_effects={}, request_id=req_id)
    assert res_start.get("error") == "REQUEST_CANCELLED"
    assert (repo.get_for_owner("dingtalk:alice", req_id) or {}).get("status") == "CANCELLED"


def test_bug11_candidate_evidence_prefers_matching_source_resume_ref(tmp_path: Path) -> None:
    tk, repo = _make_toolkit(tmp_path)
    old_trace = tmp_path / "trace_old"
    new_trace = tmp_path / "trace_new"
    for tdir, ref, text in (
        (old_trace, "intake-ref/1/old/1", "旧版销售岗简历"),
        (new_trace, "intake-ref/1/new/2", "新版运营岗简历"),
    ):
        cdir = tdir / "candidates" / "INTAKE-recruiterdev-10"
        cdir.mkdir(parents=True)
        (cdir / "candidate_decision.json").write_text(json.dumps({"source_resume_ref": ref}), encoding="utf-8")
        (cdir / "resume_facts.json").write_text(json.dumps({"raw_text": text}), encoding="utf-8")

    created = repo.create("dingtalk:alice", {"fields": {"position_title": "销售岗"}})
    req_id = created["request_id"]
    payload = dict(created["request"])
    payload["trace_dirs"] = [str(old_trace), str(new_trace)]
    repo.update_for_owner("dingtalk:alice", req_id, request=payload)
    repo.set_ranking_for_owner(
        "dingtalk:alice",
        req_id,
        [{"candidate_id": "INTAKE-recruiterdev-10", "name": "张三", "source_resume_ref": "intake-ref/1/old/1"}],
        resume_count=1,
        trace_dir=str(new_trace),
    )
    repo.next_batch("dingtalk:alice", req_id, 1)

    out = tk._get_candidate_evidence(owner="dingtalk:alice", candidate_refs=["第1个"], request_id=req_id)
    assert out["candidates"][0]["resume_highlights"]["redacted_excerpt"] == "旧版销售岗简历"

    # When the exact referenced old trace is missing, never fall back to newer trace.
    import shutil
    shutil.rmtree(old_trace)
    out_missing = tk._get_candidate_evidence(owner="dingtalk:alice", candidate_refs=["第1个"], request_id=req_id)
    cand_missing = out_missing["candidates"][0]
    assert cand_missing.get("evidence_unavailable") is True
    assert cand_missing.get("resume_highlights") == {}
    assert "新版运营岗简历" not in json.dumps(cand_missing, ensure_ascii=False)


@pytest.fixture
def shown_request(tmp_path):
    tk, repo = _make_toolkit(tmp_path)
    owner = "dingtalk:alice"
    req = repo.create(owner, {"fields": {
        "position_title": "岗位A", "position_id": 1, "extra_hard_requirements": ["A岗证书"],
    }})
    rid = req["request_id"]
    repo.set_ranking_for_owner(owner, rid, [{"candidate_id": "C1", "name": "甲", "decision": "pass"}], resume_count=1)
    repo.next_batch(owner, rid)
    return tk, repo, owner, rid


@pytest.mark.parametrize("tool, args", [
    ("get_current_batch", {}),
    ("get_candidate_evidence", {"candidate_refs": ["第1个"]}),
    ("select_candidate", {"candidate_ref": "第1个"}),
    ("pause_or_resume_request", {"action": "resume"}),
    ("pause_or_resume_request", {"action": "pause"}),
    ("retry_pending_evaluations", {}),
    ("create_or_update_request", {"position_title": "岗位B"}),
])
def test_cancelled_request_blocks_explicit_tools(shown_request, tool, args):
    tk, repo, owner, rid = shown_request
    repo.update_for_owner(owner, rid, status="CANCELLED")
    effects = {}
    result = tk.execute(tool, {**args, "request_id": rid}, owner=owner, conversation_id="c", side_effects=effects)
    assert result.get("error") == "REQUEST_CANCELLED"
    assert not effects
    assert repo.get_for_owner(owner, rid)["status"] == "CANCELLED"


@pytest.mark.parametrize("outcome", ["timeout", "success", "retry"])
def test_cancel_during_evaluation_is_terminal(shown_request, outcome):
    tk, repo, owner, rid = shown_request
    def screen(request, **kwargs):
        repo.update_for_owner(owner, rid, status="CANCELLED")
        if outcome == "timeout":
            raise TimeoutError("synthetic")
        return {"recommendations": [{"candidate_id": "C2", "name": "乙"}], "resume_count": 2}

    tk.screening = types.SimpleNamespace(screen_request=screen)
    if outcome == "retry":
        payload = repo.get_for_owner(owner, rid)["request"]
        payload["pending_evaluations"] = [{"candidate_id": "C2", "source_resume_ref": "2"}]
        repo.update_for_owner(owner, rid, request=payload)
    tool = "retry_pending_evaluations" if outcome == "retry" else "start_screening"
    effects = {}
    out = tk.execute(tool, {"request_id": rid}, owner=owner, conversation_id="c", side_effects=effects)
    assert out.get("error") == "REQUEST_CANCELLED"
    row = repo.get_for_owner(owner, rid)
    assert row["status"] == "CANCELLED"
    assert [r["candidate_id"] for r in row["ranking"]] == ["C1"]
    assert not effects
    with pytest.raises(PermissionError):
        repo.select_candidate(owner, rid, "C1")
    repo.delete_for_owner(owner, rid)
    assert repo.get_for_owner(owner, rid) is None


def test_position_change_forgets_contact_and_old_requirements(shown_request):
    tk, repo, owner, rid = shown_request
    tk._select_candidate(owner=owner, request_id=rid, candidate_ref="第1个", side_effects={})
    assert repo.get_for_owner(owner, rid)["selected_candidate_id"] == "C1"
    tk._create_or_update_request(owner=owner, conversation_id="c", side_effects={}, request_id=rid,
                                 position_title="岗位B", extra_requirements=["B岗技能"])
    updated = repo.get_for_owner(owner, rid)
    assert not updated["selected_candidate_id"]
    assert "candidate_contact" not in updated["request"]
    assert updated["request"]["fields"]["extra_hard_requirements"] == ["B岗技能"]


@pytest.mark.parametrize("build", [True, False])
def test_temp_policy_change_invalidates_shown_candidates(shown_request, monkeypatch, build):
    tk, repo, owner, rid = shown_request
    monkeypatch.setenv("RECRUITER_HR_ROLE_OWNERS", owner)
    snap = {"policy_id": "TMP-A", "criteria": [], "sources": []}
    payload = repo.get_for_owner(owner, rid)["request"]
    payload.update(temp_policy_snapshot=snap, screening_summary={"pass_count": 1},
                   pending_evaluations=[{"candidate_id": "C2"}], trace_dirs=["old"])
    repo.update_for_owner(owner, rid, request=payload)
    kwargs = dict(owner=owner, request_id=rid, side_effects={})
    if build:
        tk.policy_builder_model = object()
        monkeypatch.setattr("rn.agent.tools._build_temp_policy", lambda *a, **kw: {"snapshot": snap, "summary": {}, "issues": []})
        tk._build_temp_policy_from_jd(**kwargs, conversation_id="c", position_title="岗位A", jd_text="Python")
    else:
        tk._adjust_temp_policy(**kwargs, operations=[{"op": "add", "criterion": "Python经验", "level": "hard"}])
    row = repo.get_for_owner(owner, rid)
    assert row["status"] == "JD_READY"
    assert not row["ranking"]
    assert not row["recommended_candidate_ids"]
    assert not {"screening_summary", "trace_dirs", "pending_evaluations"} & row["request"].keys()
    assert row["request"]["fields"]["extra_hard_requirements"] == ["A岗证书"]
    assert tk._get_current_batch(**kwargs)["shown_count"] == 0


def test_refused_adjustment_preserves_valid_recommendations(shown_request, monkeypatch):
    tk, repo, owner, rid = shown_request
    monkeypatch.setenv("RECRUITER_HR_ROLE_OWNERS", owner)
    snap = {"criteria": [], "sources": []}
    payload = repo.get_for_owner(owner, rid)["request"]
    payload["temp_policy_snapshot"] = snap
    repo.update_for_owner(owner, rid, request=payload)
    result = tk._adjust_temp_policy(
        owner=owner, request_id=rid, side_effects={},
        operations=[{"op": "add", "criterion": "婚姻状况", "level": "hard"}],
    )
    assert any("拒绝" in note for note in result["changes"])
    row = repo.get_for_owner(owner, rid)
    assert row["request"]["temp_policy_snapshot"] == snap
    assert row["recommended_candidate_ids"] == ["C1"]
    assert "未育" not in redact_text("简历摘要，未育，具备三年工作经验")["redacted_text"]


@pytest.mark.parametrize("label", ["仅招男生", "仅招聘女生", "男士优先", "未育", "婚姻状况", "婚姻状态", "未 婚"])
def test_sensitive_conditions_rejected_in_add_and_promotion(label):
    snap = {"criteria": [{"criterion_id": "C1", "name": "补充项", "definition": label}], "sources": []}
    updated, _ = adjust_temp_policy_snapshot(snap, [
        {"op": "add", "criterion": label, "level": "hard"},
        {"op": "set_hard", "criterion": "补充项"},
    ])
    assert updated["criteria"] == snap["criteria"]
    assert not updated.get("hard_filter_ids")


@pytest.mark.parametrize("place", ["佛山市", "江苏省", "南京市", "北京市", "广西壮族自治区"])
def test_administrative_suffix_does_not_become_name(place):
    assert extract_name_from_metadata(filename=f"{place}-张三-简历.pdf") == "张三"
    assert extract_name_from_metadata(filename=f"{place}-简历.pdf") is None


@pytest.mark.parametrize("label", ["仅需男员工", "籍贯要求", "35岁内", "四十岁", "男", "女"])
def test_temp_sensitive_gate_all_entry_points(label):
    from rn.agent.temp_policy import contains_sensitive_criteria
    snap = {"criteria": [{"criterion_id": "C1", "name": "补充项", "definition": label}], "sources": []}
    assert contains_sensitive_criteria(snap)
    updated, _ = adjust_temp_policy_snapshot(snap, [
        {"op": "add", "criterion": label, "level": "hard"},
        {"op": "set_hard", "criterion": "补充项"},
    ])
    assert updated == snap


@pytest.mark.parametrize("heading", ["佛山市", "个人资料"])
def test_identity_fallback_uses_valid_filename(heading):
    from rn.resume_intake.processing import identity_from_text
    body = f"# {heading}\n全职 工程师"
    result = identity_from_text(body, subject="佛山市 | 工程师")
    assert not result["name"]
    assert identity_from_text(body, subject="佛山市 | 工程师", filename="佛山市-张三-简历.pdf")["name"] == "张三"


def test_redaction_preserves_work_history():
    work = "2021年生产线独立调试，2022年生物医药"
    output = redact_text(f"{work}。35岁，女，计划怀孕，婚后育有一子。")["redacted_text"]
    assert work in output
    for term in ("35岁", "女", "计划怀孕", "婚后育有一子"):
        assert term not in output


def test_same_title_replaced_jd_invalidates_old_scope(shown_request):
    from rn.resume_intake.recruitment import _extract_jd_text
    tk, repo, owner, rid = shown_request
    data = repo.get_for_owner(owner, rid)["request"]
    data.update(jd_text="旧需求", temp_policy_snapshot={"policy_id": "P1"}, intake_snapshot={"key": "old"})
    repo.update_for_owner(owner, rid, request=data, jd={"summary": "旧结构"})
    tk._create_or_update_request(owner=owner, conversation_id="c", side_effects={}, request_id=rid,
                                 position_title="岗位A", jd_text="新需求")
    row = repo.get_for_owner(owner, rid)
    assert row["status"] == "JD_READY"
    assert _extract_jd_text(row, {}) == "新需求"
    assert not row["ranking"] and not row["recommended_candidate_ids"]
    assert not row["request"].get("temp_policy_snapshot")
    assert not row["request"].get("intake_snapshot")


def test_change_before_first_binding_rejects_late_writes(shown_request):
    tk, repo, owner, rid = shown_request
    old = repo.update_for_owner(owner, rid, status="SCREENING")
    tk._create_or_update_request(owner=owner, conversation_id="c", side_effects={}, request_id=rid,
                                 position_title="岗位B", position_id=2)
    with pytest.raises(ValueError, match="SCREENING_SNAPSHOT_CHANGED"):
        repo.bind_intake_snapshot(owner, rid, None, {"key": "A", "position_id": "1"})
    with pytest.raises(ValueError, match="SCREENING_SNAPSHOT_CHANGED"):
        tk._store_evaluations(owner, old, {"recommendations": [{"candidate_id": "C1"}]})
    with pytest.raises(ValueError, match="SCREENING_SNAPSHOT_CHANGED"):
        repo.update_for_owner(owner, rid, request=old["request"], status="SCREENING")
    with pytest.raises(ValueError, match="SCREENING_SNAPSHOT_CHANGED"):
        repo.next_batch(owner, rid, expected_revision=0)
    row = repo.get_for_owner(owner, rid)
    assert row["position_id"] == 2 and row["status"] == "JD_READY" and not row["ranking"]
    assert repo.bind_intake_snapshot(owner, rid, None, {"key": "B", "position_id": "2"},
                                     expected_revision=1)["key"] == "B"


@pytest.mark.parametrize("names,ref", [(["张三","张三"],"张三"), (["张三","张四"],"张")])
def test_ambiguous_candidates_must_be_disambiguated(shown_request, names, ref):
    tk, repo, owner, rid = shown_request
    ranking = [{"candidate_id": f"C{i}", "name": name, "decision": "pass"} for i, name in enumerate(names, 2)]
    repo.set_ranking_for_owner(owner, rid, ranking, resume_count=2)
    repo.next_batch(owner, rid)
    effects = {}
    def select(value):
        return tk._select_candidate(owner=owner, side_effects=effects, request_id=rid, candidate_ref=value)
    assert "error" in select(ref)
    assert not repo.get_for_owner(owner, rid)["selected_candidate_id"]
    assert select("第2个")["status"] == "SELECTED"
    assert "error" in select(ref)
    assert repo.get_for_owner(owner, rid)["selected_candidate_id"] == "C3"
    assert "resume_delivery" not in effects


def test_waiting_preserves_shown_and_selected(shown_request):
    tk, repo, owner, rid = shown_request
    from types import SimpleNamespace
    tk.delivery = SimpleNamespace(prepare=lambda row: {"filename": row["selected_candidate_id"] + ".pdf"})
    args = dict(owner=owner, request_id=rid, side_effects={})
    tk._select_candidate(**args, candidate_ref="C1")
    assert repo.next_batch(owner, rid) == []
    assert tk._redeliver_resume(**args)["resume_delivery_prepared"]
    tk.screening = SimpleNamespace(screen_request=lambda row: {
        "recommendations": [{"candidate_id": "C2", "decision": "pass", "name": "乙"}], "resume_count": 2,
    })
    tk._start_screening(**args)
    row = repo.get_for_owner(owner, rid)
    assert [x["candidate_id"] for x in row["ranking"]] == ["C1", "C2"]
    assert tk._resolve_shown_candidate(row, "第1个")["candidate_id"] == "C2"
    assert tk._resolve_shown_candidate(row, "C1")["name"] == "甲"
    assert tk._redeliver_resume(**args)["resume_delivery_prepared"]


def test_concurrent_next_batch_disjoint(shown_request):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    _, repo, owner, rid = shown_request
    rows = [{"candidate_id": f"C{i}", "decision": "pass"} for i in range(2, 8)]
    repo.set_ranking_for_owner(owner, rid, rows, resume_count=6)
    ready = Barrier(2)

    def advance():
        ready.wait(timeout=5)
        return [x["candidate_id"] for x in repo.next_batch(owner, rid, 3)]

    with ThreadPoolExecutor(2) as pool:
        batches = list(pool.map(lambda _: advance(), range(2)))
    assert sorted(batches) == [["C2", "C3", "C4"], ["C5", "C6", "C7"]]
    assert repo.next_batch(owner, rid) == []


def test_blocking_draft_cannot_start_or_replace_request(shown_request, monkeypatch):
    tk, repo, owner, rid = shown_request
    tk.policy_builder_model = object()
    monkeypatch.setenv("RECRUITER_HR_ROLE_OWNERS", owner)
    monkeypatch.setattr("rn.agent.tools._build_temp_policy", lambda *a, **kw: {
        "snapshot": {"snapshot_sha256": "blocked"}, "issues": [{"severity": "blocking"}], "summary": {},
    })
    result = tk._build_temp_policy_from_jd(owner=owner, request_id=rid, conversation_id="c",
                                           side_effects={}, position_title="岗位A", jd_text="测试")
    assert result["error"] == "TEMP_POLICY_BLOCKED"
    assert "temp_policy_snapshot" not in repo.get_for_owner(owner, rid)["request"]


def test_bind_intake_snapshot_and_pool_accepts_dataclass_tuples(tmp_path):
    from dataclasses import asdict
    from rn.hiring_requests import HiringRequestRepository
    from rn.resume_screening.decision.policy_registry import PolicyRoute

    repo = HiringRequestRepository(tmp_path / "requests.sqlite3")
    owner = "dingtalk:alice"
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员"}})
    rid = row["request_id"]
    route = PolicyRoute(
        policy_id="hrssc_v1",
        version=1,
        profile_ids=("P1", "P2"),
        titles=("HRSSC专员",),
        retrieval_queries=("HRSSC", "社保公积金"),
    )
    binding = {
        "task_id": "t1",
        "key": "k1",
        "position_id": "12",
        "policy_sha256": "abc",
        "namespace": "ns",
        "shown_candidate_ids": [],
        "route": asdict(route),
    }
    stored = repo.bind_intake_snapshot(owner, rid, None, binding, expected_revision=0)
    assert isinstance(stored["route"]["titles"], list)
    pooled = repo.bind_intake_pool(owner, rid, binding, [{"resume_id": 1}])
    assert pooled["pool_refs"] == [{"resume_id": 1}]


def test_experience_claim_and_date_header_duration():
    from match.policy_evidence.experience import cited_experience_months

    segments = {
        "s1": {"section": "summary", "segment_kind": "text", "text": "从业背景：4 年的生信领域从业经历"},
        "s2": {"section": "summary", "segment_kind": "text", "text": "工作年限：6年经验"},
        "s3": {
            "section": "work",
            "segment_kind": "experience_date",
            "experience_id": "exp-1",
            "text": "2024.07 - 至今 | 杭州样例科技有限公司 | 生信分析工程师",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "s1", "quote": segments["s1"]["text"]}}], segments) == 48
    assert cited_experience_months([{"source_ref": {"segment_id": "s2", "quote": segments["s2"]["text"]}}], segments) == 72
    assert cited_experience_months([{"source_ref": {"segment_id": "s3", "quote": segments["s3"]["text"]}}], segments) >= 24


def test_policy_v2_default_rules_work_experience_is_non_hard_must():
    from match.policy_evidence.policy_v2 import resolve_policy_v2_rule
    from match.policy_evidence.policy_v2_builder import _rule

    for hard_kind in ("education", "major", "certificate"):
        res = resolve_policy_v2_rule(
            requirement_kind=hard_kind, explicit_level=None, explicit_hard=False, allows_exception=False
        )
        assert res["level"] == "must" and res["hard_filter"] is True and res["basis"] == "default_gate"
        pref = resolve_policy_v2_rule(
            requirement_kind=hard_kind, explicit_level="preferred", explicit_hard=False, allows_exception=False
        )
        assert pref["level"] == "preferred" and pref["hard_filter"] is False

    exp_default = resolve_policy_v2_rule(
        requirement_kind="work_experience", explicit_level=None, explicit_hard=False, allows_exception=False
    )
    assert exp_default["level"] == "must" and exp_default["hard_filter"] is False
    exp_hard = resolve_policy_v2_rule(
        requirement_kind="work_experience", explicit_level=None, explicit_hard=True, allows_exception=False
    )
    assert exp_hard["level"] == "must" and exp_hard["hard_filter"] is True

    # Builder _rule forces work_experience to non-hard must even if LLM sets explicit_hard=True
    issues: list = []
    req_unit = [{"clause_type": "requirement", "polarity": "affirmative", "explicit_level": None, "source_refs": []}]
    pref_unit = [{"clause_type": "preference", "polarity": "affirmative", "explicit_level": "preferred", "source_refs": []}]

    exp_rule, exp_basis = _rule(
        {"requirement_kind": "work_experience", "dimension": "experience", "explicit_hard": True, "allows_exception": False, "requirement_ids": ["R1"], "definition": "2年经验"},
        req_unit, "CRT-EXP", [], issues,
    )
    assert exp_rule["level"] == "must" and exp_rule["hard_filter"] is False
    assert exp_basis["explicit_hard"] is False

    major_rule, _ = _rule(
        {"requirement_kind": "major", "dimension": "qualification", "explicit_hard": False, "allows_exception": False, "requirement_ids": ["R2"], "definition": "医学检验专业"},
        req_unit, "CRT-MAJ", [], issues,
    )
    assert major_rule["level"] == "must" and major_rule["hard_filter"] is True

    cert_rule, _ = _rule(
        {"requirement_kind": "certificate", "dimension": "qualification", "explicit_hard": False, "allows_exception": False, "requirement_ids": ["R3"], "definition": "检验师资格证或一年内考取资质"},
        req_unit, "CRT-CERT", [], issues,
    )
    assert cert_rule["level"] == "must" and cert_rule["hard_filter"] is True

    pcr_pref_rule, _ = _rule(
        {"requirement_kind": "certificate", "dimension": "qualification", "explicit_hard": False, "allows_exception": False, "requirement_ids": ["R4"], "definition": "有PCR上岗证者优先"},
        pref_unit, "CRT-PCR", [], issues,
    )
    assert pcr_pref_rule["level"] == "preferred" and pcr_pref_rule["hard_filter"] is False

    duty_unit = [{"clause_type": "responsibility", "polarity": "affirmative", "explicit_level": "must", "source_refs": []}]
    duty_rule, duty_basis = _rule(
        {"requirement_kind": "other", "dimension": "capability", "explicit_hard": True, "allows_exception": False, "requirement_ids": ["R5"], "definition": "协助三甲医院开展科研工作"},
        duty_unit, "CRT-DUTY", [], issues,
    )
    assert duty_rule["level"] == "must" and duty_rule["hard_filter"] is False
    assert duty_basis["explicit_hard"] is False
    assert duty_basis["explicit_level"] == "must"

    duty_pref_unit = [{"clause_type": "responsibility", "polarity": "affirmative", "explicit_level": "preferred", "source_refs": []}]
    duty_pref_rule, _ = _rule(
        {"requirement_kind": "other", "dimension": "capability", "explicit_hard": False, "allows_exception": False, "requirement_ids": ["R6"], "definition": "有跨部门科研转化经验者优先"},
        duty_pref_unit, "CRT-DUTY-PREF", [], issues,
    )
    assert duty_pref_rule["level"] == "preferred" and duty_pref_rule["hard_filter"] is False

    req_other_rule, _ = _rule(
        {"requirement_kind": "other", "dimension": "capability", "explicit_hard": False, "allows_exception": False, "requirement_ids": ["R7"], "definition": "熟悉Python等工具"},
        req_unit, "CRT-REQ-OTHER", [], issues,
    )
    assert req_other_rule["level"] == "must" and req_other_rule["hard_filter"] is False

    exc_rule, _ = _rule(
        {"requirement_kind": "other", "dimension": "experience", "explicit_hard": False, "allows_exception": True, "requirement_ids": ["R8"], "definition": "无需相关工作经验"},
        req_unit, "CRT-EXC", [], issues,
    )
    assert exc_rule["level"] == "preferred" and exc_rule["hard_filter"] is False


def test_evidence_guidelines_v11_and_phd_experience_duration():
    from match.policy_evidence.contracts import sha256_text
    from match.policy_evidence.evidence_guidelines import (
        EVIDENCE_GUIDELINES_VERSION,
        _RULES,
        evidence_guidelines_ref,
        load_evidence_guidelines,
    )
    from match.policy_evidence.experience import cited_experience_months

    assert EVIDENCE_GUIDELINES_VERSION == "match-evidence-guidelines/1.2"
    ref_v12 = evidence_guidelines_ref()
    assert ref_v12["version"] == "match-evidence-guidelines/1.2"
    loaded_v12 = load_evidence_guidelines(ref_v12)
    assert "默认含本数" in loaded_v12
    assert "硕士、博士研究生在读期间" in loaded_v12
    assert "区间年限表述" in loaded_v12
    assert "等相关专业" in loaded_v12
    assert "开放表述" in loaded_v12
    assert "封闭限定" in loaded_v12
    assert "统一判为满足" in loaded_v12
    assert "复合工作项判据" in loaded_v12
    assert "国家临检中心" in loaded_v12
    assert "二代测序" in loaded_v12
    # Old frozen 1.0 and 1.1 policies must continue to validate without hash mismatch
    for old_ver in ("match-evidence-guidelines/1.0", "match-evidence-guidelines/1.1"):
        old_ref = {"version": old_ver, "sha256": sha256_text(_RULES[old_ver])}
        assert load_evidence_guidelines(old_ref) == _RULES[old_ver]

    segments = {
        "p_date": {
            "section": "education",
            "segment_kind": "experience_date",
            "experience_id": "phd-1",
            "text": "2020.09-至今(2026.06)",
        },
        "p_body": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": "phd-1",
            "text": "浙江大学 生物信息学 博士在读",
        },
        "u_date": {
            "section": "education",
            "segment_kind": "experience_date",
            "experience_id": "ug-1",
            "text": "2016.09-2020.06",
        },
        "u_body": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": "ug-1",
            "text": "样例大学 生物科学 本科",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "p_date", "quote": "2020.09-至今(2026.06)"}}], segments) >= 24
    assert cited_experience_months([{"source_ref": {"segment_id": "u_date", "quote": "2016.09-2020.06"}}], segments) == 0

    # experience_id=None PhD education segment with date-only quote
    no_id_segments = {
        "p_no_id": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": None,
            "text": "2020.09-至今(2026.06)\n哈尔滨医科大学\n生物医学工程| 博士",
        },
        "mis_sec_work": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": None,
            "text": "2024.07 - 至今 | 杭州样例科技有限公司 | 生信分析工程师",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "p_no_id", "quote": "2020.09-至今(2026.06)"}}], no_id_segments) >= 24
    assert cited_experience_months([{"source_ref": {"segment_id": "mis_sec_work", "quote": "2024.07 - 至今 | 杭州样例科技有限公司 | 生信分析工程师"}}], no_id_segments) >= 24

    # PDF-wrapped claim, unknown-section experience_date without experience_id, and pure bachelor guard
    edge_segments = {
        "wrap_claim": {
            "section": "summary",
            "segment_kind": "body",
            "experience_id": None,
            "text": "拥有3 年连续临床遗传咨询与变异解\n读全职工作经验",
        },
        "unk_date": {
            "section": "unknown",
            "segment_kind": "experience_date",
            "experience_id": None,
            "text": "2022年08月  - 至今",
        },
        "unk_duty": {
            "section": "unknown",
            "segment_kind": "body",
            "experience_id": None,
            "text": "1. 报告出具：深耕基因检测报告出具全流程，累计审核并签发高质量报告超3万份",
        },
        "unk_ug": {
            "section": "unknown",
            "segment_kind": "body",
            "experience_id": None,
            "text": "2016.09-2020.06 某某大学 生物科学 本科",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "wrap_claim", "quote": edge_segments["wrap_claim"]["text"]}}], edge_segments) >= 36
    assert cited_experience_months(
        [
            {"source_ref": {"segment_id": "unk_date", "quote": "2022年08月  - 至今"}},
            {"source_ref": {"segment_id": "unk_duty", "quote": edge_segments["unk_duty"]["text"]}},
        ],
        edge_segments,
    ) >= 24
    assert cited_experience_months([{"source_ref": {"segment_id": "unk_ug", "quote": edge_segments["unk_ug"]["text"]}}], edge_segments) == 0


def test_assess_consistency_preserves_reasoning_summary_on_conflict():
    from match.policy_evidence.reviewer import _assess_consistency
    from match.resume.segments import build_resume_segments

    segmented = build_resume_segments("熟悉二代测序数据分析流程，完成多例临床报告解读。")
    seg = segmented["segments"][0]
    criterion = {
        "criterion_id": "CRT-NGS001",
        "name": "了解高通量测序技术原理",
        "dimension": "capability",
        "level": "must",
        "definition": "了解高通量测序技术原理/方法",
        "action": "了解",
        "object": "高通量测序",
        "qualifiers": {"numbers": [], "conditions": [], "exceptions": []},
        "evidence_standard": {
            "required_facts": ["了解高通量测序技术原理/方法"],
            "allowed_evidence_kinds": ["work_experience"],
            "direct_rule": "体现相关经验",
            "partial_rule": "仅部分体现",
            "contradiction_rule": "明确不了解",
        },
        "source_refs": [],
        "verification_methods": ["resume"],
    }
    first = {
        "criterion_id": "CRT-NGS001",
        "criterion_result": "unknown",
        "evidence_status": "partial",
        "evidence": [{"source_id": seg["segment_id"], "quote": "熟悉二代测序数据分析流程"}],
        "reasoning_summary": "仅提及二代测序流程，未展开原理细节。",
    }
    second = {
        "criterion_id": "CRT-NGS001",
        "criterion_result": "satisfied",
        "evidence_status": "confirmed",
        "evidence": [{"source_id": seg["segment_id"], "quote": "熟悉二代测序数据分析流程"}],
        "reasoning_summary": "二代测序即高通量测序，具备实际应用经验。",
    }
    result = _assess_consistency(criterion, first, second, segmented=segmented, mode="ternary")
    assert result["criterion_result"] == "unknown"
    assert "分歧" in result["reasoning_summary"]
    assert "①部分匹配" in result["reasoning_summary"]
    assert "②满足" in result["reasoning_summary"]
    assert "仅提及二代测序流程" in result["reasoning_summary"]
    assert "二代测序即高通量测序" in result["reasoning_summary"]


def test_jd_ir_rejects_bundled_experience_and_skill_and_allows_repair():
    from match.policy_evidence.contracts import PolicyEvidenceError
    from match.policy_evidence.jd_ir import _preserve_repair_semantics, _validate_response
    from match.policy_evidence.source import prepare_source_bundle

    def _mk_req(ref: str, quote: str, numbers: list | None = None, clause_id: str = ""):
        return {
            "ref": ref,
            "clause_type": "requirement",
            "subject": "候选人",
            "predicate": "具备",
            "object": quote,
            "qualifiers": {
                "numbers": numbers or [],
                "domains": [],
                "tools": [],
                "methods": [],
                "degree": None,
                "scope": None,
                "other": [],
            },
            "explicit_level": None,
            "conditions": [],
            "polarity": "affirmative",
            "source_quotes": [{"clause_id": clause_id, "quote": quote}],
            "residual_information": [],
        }

    bundled_text = "2年以上相关工作经验，熟悉常用的生物信息学工具和软件，如Python、R、shell等"
    bundle = prepare_source_bundle(f"任职要求：\n{bundled_text}", None, semantic_sections=True)
    sources = {s["source_id"]: s for s in bundle["sources"]}
    clauses = {c["clause_id"]: c for c in bundle["clauses"]}
    target_clause = next(c for c in bundle["clauses"] if bundled_text in c["text"])
    cid = target_clause["clause_id"]
    other_cov = [
        {"clause_id": c["clause_id"], "disposition": "excluded", "member_refs": [], "reason": "标题"}
        for c in bundle["clauses"]
        if c["clause_id"] != cid
    ]
    num_item = {
        "operator": "gte",
        "value": 2,
        "upper_value": None,
        "unit": "年",
        "scope": "相关工作经验",
        "source_quote": {"clause_id": cid, "quote": "2年以上相关工作经验"},
    }
    raw_bundled = {
        "requirements": [_mk_req("r1", bundled_text, numbers=[num_item], clause_id=cid)],
        "logic_groups": [],
        "coverage": other_cov + [{"clause_id": cid, "disposition": "requirement", "member_refs": ["r1"], "reason": "要求"}],
        "issues": [],
    }
    with pytest.raises(PolicyEvidenceError) as exc_info:
        _validate_response(raw_bundled, clauses, sources)
    assert exc_info.value.code == "MODEL_INVALID_OUTPUT"
    assert exc_info.value.details["path"] == "requirements[0]"

    raw_split = {
        "requirements": [
            _mk_req("r1", "2年以上相关工作经验", numbers=[num_item], clause_id=cid),
            _mk_req("r2", "熟悉常用的生物信息学工具和软件，如Python、R、shell等", clause_id=cid),
        ],
        "logic_groups": [],
        "coverage": other_cov + [{"clause_id": cid, "disposition": "requirement", "member_refs": ["r1", "r2"], "reason": "拆分"}],
        "issues": [],
    }
    validated = _validate_response(raw_split, clauses, sources)
    assert len(validated["requirements"]) == 2
    # _preserve_repair_semantics must allow modifying requirements[0] and appending requirements[1]
    _preserve_repair_semantics(raw_bundled, raw_split, "requirements[0]")

    # Non-bundled single-predicate requirement must not trigger false positive
    single_text = "2年以上Python开发经验"
    bundle_single = prepare_source_bundle(single_text, None, semantic_sections=True)
    s_sources = {s["source_id"]: s for s in bundle_single["sources"]}
    s_clauses = {c["clause_id"]: c for c in bundle_single["clauses"]}
    s_cid = bundle_single["clauses"][0]["clause_id"]
    raw_single = {
        "requirements": [_mk_req("r1", single_text, clause_id=s_cid)],
        "logic_groups": [],
        "coverage": [{"clause_id": s_cid, "disposition": "requirement", "member_refs": ["r1"], "reason": "单一要求"}],
        "issues": [],
    }
    assert len(_validate_response(raw_single, s_clauses, s_sources)["requirements"]) == 1


def test_mineru_blank_line_education_anchoring_phd_vs_bachelor():
    from match.policy_evidence.experience import cited_experience_months
    from match.resume.segments import build_resume_segments

    mineru_md = (
        "## 教育经历\n\n"
        "2020.09-至今(2026.06)\n\n"
        "哈尔滨医科大学\n\n"
        "生物医学工程 | 博士（推荐免试）\n\n"
        "2016.09-2020.06\n\n"
        "哈尔滨医科大学\n\n"
        "生物医学工程 | 学士\n"
    )
    segmented = build_resume_segments(mineru_md, experience_evidence=True)
    segs = {s["segment_id"]: s for s in segmented["segments"]}
    phd_date = next(s for s in segs.values() if s.get("segment_kind") == "experience_date" and "2020.09" in s["text"])
    phd_deg = next(s for s in segs.values() if "博士" in s["text"])
    ug_date = next(s for s in segs.values() if s.get("segment_kind") == "experience_date" and "2016.09" in s["text"])
    ug_deg = next(s for s in segs.values() if "学士" in s["text"])

    assert phd_date["experience_id"] is not None
    assert phd_date["experience_id"] == phd_deg["experience_id"]
    assert ug_date["experience_id"] is not None
    assert ug_date["experience_id"] == ug_deg["experience_id"]
    assert phd_date["experience_id"] != ug_date["experience_id"]

    assert cited_experience_months(
        [{"source_ref": {"segment_id": phd_date["segment_id"], "quote": phd_date["text"]}}], segs
    ) >= 24
    assert cited_experience_months(
        [{"source_ref": {"segment_id": ug_date["segment_id"], "quote": ug_date["text"]}}], segs
    ) == 0


def test_p1_reasoning_label_conflict_guardrail():
    from match.policy_evidence.grounding import build_criterion_assessment
    from match.resume.segments import build_resume_segments

    segmented = build_resume_segments("服务400+员工，具备相关经验。")
    seg = segmented["segments"][0]
    criterion = {
        "criterion_id": "CRT-P1A",
        "name": "千人体量经验",
        "dimension": "experience",
        "level": "preferred",
        "definition": "具有千人体量服务经验",
        "verification_methods": ["resume"],
        "evidence_standard": {
            "required_facts": ["服务千人以上"],
            "partial_rule": "明显低于千人",
            "contradiction_rule": "无",
        },
        "source_refs": [],
    }
    for bad_reason in (
        "临床基因检测报告解读经验累计不足24个月，仅约12个月，故判部分支撑。",
        "经复核，400+未达千人，应为部分支撑。",
        "未逐字明确客户为三甲医院，属部分缺口，整体按充分支撑处理。",
    ):
        res = build_criterion_assessment(
            criterion,
            {
                "criterion_id": "CRT-P1A",
                "criterion_result": "satisfied",
                "evidence_status": "confirmed",
                "evidence": [{"source_id": seg["segment_id"], "quote": "服务400+员工"}],
                "reasoning_summary": bad_reason,
            },
            segmented_resume=segmented,
            mode="ternary",
            v2_rules={"practice_required": False, "experience_threshold": None, "prohibited_fact": False},
        )
        assert res["criterion_result"] == "unknown"
        assert res["evidence_status"] == "partial"
        assert "reasoning_label_conflict" in res["review_reasons"]

    ok_res = build_criterion_assessment(
        criterion,
        {
            "criterion_id": "CRT-P1A",
            "criterion_result": "satisfied",
            "evidence_status": "confirmed",
            "evidence": [{"source_id": seg["segment_id"], "quote": "服务400+员工"}],
            "reasoning_summary": "不少于2篇SCI，不低于24个月，满足要求。",
        },
        segmented_resume=segmented,
        mode="ternary",
        v2_rules={"practice_required": False, "experience_threshold": None, "prohibited_fact": False},
    )
    assert ok_res["criterion_result"] == "satisfied"
    assert ok_res["evidence_status"] == "confirmed"
    assert "reasoning_label_conflict" not in ok_res["review_reasons"]

    for valid_reason in (
        "工作28个月，虽未达3年上限，但已满2年下限要求。",
        "并非仅属部分支撑，而是充分支撑。",
        "不按部分支撑处理，已满足要求。",
    ):
        ok_valid = build_criterion_assessment(
            criterion,
            {
                "criterion_id": "CRT-P1A",
                "criterion_result": "satisfied",
                "evidence_status": "confirmed",
                "evidence": [{"source_id": seg["segment_id"], "quote": "服务400+员工"}],
                "reasoning_summary": valid_reason,
            },
            segmented_resume=segmented,
            mode="ternary",
            v2_rules={"practice_required": False, "experience_threshold": None, "prohibited_fact": False},
        )
        assert ok_valid["criterion_result"] == "satisfied"
        assert "reasoning_label_conflict" not in ok_valid["review_reasons"]


def test_p1_bracketed_end_date_self_claim_guardrail_and_masters_duration():
    from match.policy_evidence.experience import cited_experience_months
    from match.resume.text_parsing import parse_month_interval, parse_month_interval_info

    # Bracketed end-date truncates instead of stretching to today
    s1, e1, open1 = parse_month_interval_info("2020.09-至今(2026.06)")
    assert open1 is False
    assert e1 - s1 == 70
    s2, e2, open2 = parse_month_interval_info("2023.09-至今（预计2026.07毕业）")
    assert open2 is False
    assert e2 - s2 == 35
    assert parse_month_interval("2020.09-至今(2026.06)") == (s1, e1)

    # Half-year self-claim caps open-ended `至今` extrapolation (1年半 = 18m < 24m)
    segs_half = {
        "hdr": {"section": "summary", "segment_kind": "body", "experience_id": None, "text": "1年半科研服务经验"},
        "w1": {
            "section": "work",
            "segment_kind": "experience_date",
            "experience_id": "e1",
            "text": "2024.07 - 至今 | 样例公司 | 医学经理",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "w1", "quote": segs_half["w1"]["text"]}}], segs_half) == 18

    # Explicit 1年 work claim caps open-ended work-only span, but does NOT suppress closed Master's research (口径2)
    segs_master = {
        "hdr": {"section": "summary", "segment_kind": "body", "experience_id": None, "text": "工作经验：1年"},
        "w1": {
            "section": "work",
            "segment_kind": "experience_date",
            "experience_id": "w1",
            "text": "2025.6 - 至今 | 样例公司 | 生信分析",
        },
        "m_date": {
            "section": "education",
            "segment_kind": "experience_date",
            "experience_id": "m1",
            "text": "2022.9 - 2025.6",
        },
        "m_body": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": "m1",
            "text": "温州医科大学 生物医学工程 研究生",
        },
        "u_date": {
            "section": "education",
            "segment_kind": "experience_date",
            "experience_id": "u1",
            "text": "2018.9 - 2022.6",
        },
        "u_body": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": "u1",
            "text": "哈尔滨医科大学 生物医学工程 本科",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "w1", "quote": segs_master["w1"]["text"]}}], segs_master) == 12
    assert cited_experience_months([{"source_ref": {"segment_id": "m_date", "quote": "2022.9 - 2025.6"}}], segs_master) == 34
    assert cited_experience_months(
        [
            {"source_ref": {"segment_id": "w1", "quote": segs_master["w1"]["text"]}},
            {"source_ref": {"segment_id": "m_date", "quote": "2022.9 - 2025.6"}},
        ],
        segs_master,
    ) >= 34
    # Bachelor education still strictly returns 0
    assert cited_experience_months([{"source_ref": {"segment_id": "u_date", "quote": "2018.9 - 2022.6"}}], segs_master) == 0

    # Prefix quote against bracketed experience_date still resolves full bracketed span (70m, not 0)
    segs_prefix = {
        "phd_date": {
            "section": "education",
            "segment_kind": "experience_date",
            "experience_id": "p1",
            "text": "2020.09-至今(2026.06)",
        },
        "phd_body": {
            "section": "education",
            "segment_kind": "body",
            "experience_id": "p1",
            "text": "哈尔滨医科大学 生物医学工程 博士",
        },
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "phd_date", "quote": "2020.09-至今"}}], segs_prefix) == 70

    # Inline self_evaluation claim and work-section colon claim cap open-ended `至今` even when uncited
    segs_inline = {
        "se": {"section": "self_evaluation", "segment_kind": "body", "experience_id": None, "text": "浙大药学本硕，1年半科研服务经验"},
        "w1": {"section": "work", "segment_kind": "experience_date", "experience_id": "e1", "text": "2024.07 - 至今 | 样例公司 | 医学经理"},
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "w1", "quote": segs_inline["w1"]["text"]}}], segs_inline) == 18

    segs_work_hdr = {
        "wh": {"section": "work", "segment_kind": "body", "experience_id": None, "text": "工作经验：1年"},
        "w1": {"section": "work", "segment_kind": "experience_date", "experience_id": "e1", "text": "2025.6 - 至今 | 样例公司 | 生信分析"},
    }
    assert cited_experience_months([{"source_ref": {"segment_id": "w1", "quote": segs_work_hdr["w1"]["text"]}}], segs_work_hdr) == 12
