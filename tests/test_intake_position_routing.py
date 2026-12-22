from types import SimpleNamespace

import pytest

from rn.resume_intake.recruitment import IntakeScreeningSource, PositionRequired, identify_position_from_jd
from rn.resume_screening.decision.policy_registry import PolicyRoute
from rn.resume_screening.decision.screening_v5 import HiringDecisionScreeningService


class _FakeModel:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def generate(self, prompt, payload, schema, timeout_seconds=45):
        self.calls.append(payload)
        return self.response


def test_direct_position_pool_bypasses_keyword_filtering():
    rows = {
        "ref-1": {
            "candidate_id": "C-1",
            "source_resume_ref": "ref-1",
            "raw_text": "完全不包含任何写死关键词的直投简历正文",
            "location": "",
        },
        "ref-2": {
            "candidate_id": "C-2",
            "source_resume_ref": "ref-2",
            "raw_text": "包含 HRSSC 和 社保 公积金",
            "location": "",
        },
    }

    class _FakeScoped:
        def eligible_candidates(self, limit=None):
            data = list(rows.values())
            return data if limit is None else data[:limit]

        def search_candidates(self, query, limit=20):
            raise AssertionError("keyword search_candidates must not be called in direct pool mode")

    service = HiringDecisionScreeningService(
        resume_repo=_FakeScoped(),
        profile_repo=None,
        jd_repo=None,
        engine="policy_evidence",
        pool_limit=30,
    )
    route = PolicyRoute(
        policy_id="POL-HRSSC",
        version=1,
        profile_ids=(),
        titles=("HRSSC专员",),
        retrieval_queries=("HRSSC", "社保", "公积金", "SSC"),
        default_location="",
    )
    recall = {}
    pool = service._pool(
        {"request_id": "REQ-1", "position_title": "HRSSC专员", "request": {"fields": {}}},
        None,
        route=route,
        policy_snapshot={"snapshot_sha256": "a" * 64, "sources": []},
        recall=recall,
    )
    assert [r["candidate_id"] for r in pool] == ["C-1", "C-2"]
    assert recall["mode"] == "position_pool_direct"
    assert recall["vector_fallback_reason"] == "VECTOR_INDEX_NOT_CONFIGURED"
    assert recall["pool_candidates"] == 2


def test_identify_position_from_jd_filters_unknown_ids():
    positions = [
        {"id": 12, "position_name": "HRSSC专员", "app_count": 13},
        {"id": 7, "position_name": "27届-精准共建店长管培生(集团总部)", "app_count": 8},
    ]
    model = _FakeModel({"matched_position_ids": [12, 999, 12], "confidence": "high", "reason": "ok"})
    res = identify_position_from_jd("负责 SSC 入转调离与多省份社保公积金", positions, model=model)
    assert res == {"matched_position_ids": [12], "confidence": "high", "reason": "ok"}


def test_intake_source_scope_uses_llm_matcher_and_requires_confirm_when_ambiguous():
    positions = [
        {"id": 7, "position_name": "27届-精准共建店长管培生(集团总部)", "app_count": 8},
        {"id": 12, "position_name": "HRSSC专员", "app_count": 13},
        {"id": 13, "position_name": "精准店长管培生(总部)", "app_count": 0},
    ]
    frozen = []

    class _FakeArtifacts:
        def put(self, obj):
            pass

    class _FakeStore:
        namespace = "intake/v1/test"
        artifacts = _FakeArtifacts()

        def position(self, title, *, create=False):
            raise ValueError("unknown")

        def active_positions(self):
            return positions

        def freeze(self, task, pid, as_of, policy_hash, months):
            frozen.append(pid)
            return "b" * 64

        def restore(self, task, key):
            return SimpleNamespace(policy_sha256="c" * 64, position_id=str(frozen[-1]), members=())

    from rn.resume_intake.db.facts import canonical, digest

    policy = {"sources": [{"kind": "jd", "content": "SSC 入转调离 社保公积金"}]}
    p_hash = digest(canonical(policy))

    class _StoreWithHash(_FakeStore):
        def restore(self, task, key):
            return SimpleNamespace(policy_sha256=p_hash, position_id=str(frozen[-1]), members=())

    # 1) High-confidence single hit resolves automatically
    high_src = IntakeScreeningSource(
        _StoreWithHash(),
        position_matcher=lambda jd, active, title_hint="": {"matched_position_ids": [12], "confidence": "high", "reason": "exact"},
    )
    req_high = {"request_id": "REQ-HIGH", "owner_staff_id": "u1", "request": {"fields": {}}}
    scoped = high_src.scope(req_high, policy)
    assert frozen == [12]
    assert scoped.binding["position_id"] == "12"

    # 2) Multi-match or medium confidence raises PositionRequired with suggested candidates
    amb_src = IntakeScreeningSource(
        _StoreWithHash(),
        position_matcher=lambda jd, active, title_hint="": {"matched_position_ids": [7, 13], "confidence": "medium", "reason": "variants"},
    )
    with pytest.raises(PositionRequired) as exc_info:
        amb_src.scope({"request_id": "REQ-AMB", "owner_staff_id": "u1", "request": {"fields": {}}}, policy)
    assert [c["id"] for c in exc_info.value.candidates] == [7, 13]
