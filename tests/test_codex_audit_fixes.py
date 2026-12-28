"""Regression tests for the 9 Codex-audit bug fixes."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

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
    engine.sync_once(direction="both")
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
