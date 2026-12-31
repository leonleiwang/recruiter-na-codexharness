from __future__ import annotations

from pathlib import Path

from rn.agent.renderer import render_candidate_batch, render_screening_overview
from rn.hiring_requests import HiringRequestRepository
from rn.hiring_workflow_v5 import _classify_intent_semantic, _selection_reference
from rn.notable_sync.screening_sync import build_screening_result_records
from rn.resume_screening.decision.tiering import TIER_BADGES, assign_candidate_tiers


def _cand(
    cid: str,
    name: str,
    *,
    core: int,
    matched: int | None = None,
    total: int = 8,
    mismatch: int = 0,
    unconf_hard: int = 0,
    tag_statuses: list[dict] | None = None,
    hard_items: list[dict] | None = None,
) -> dict:
    return {
        "candidate_id": cid,
        "name": name,
        "decision": "pass",
        "readiness": "needs_verification" if unconf_hard > 0 else "ready",
        "confirmed_core_capability_count": core,
        "confirmed_must_mismatch_count": mismatch,
        "unconfirmed_hard_filter_count": unconf_hard,
        "matched_tag_count": core if matched is None else matched,
        "applicable_tag_count": total,
        "matched_tag_names": ["核心能力"],
        "tag_statuses": tag_statuses or [],
        "hard_check_summary": {"pass": True, "mode": "policy_v2", "items": hard_items or []},
        "recommendation_reasons": ["核心业务对口：有相关项目经验"],
        "needs_verification": [],
        "interview_focus": [],
        "summary": {"current_position": "生信经理", "degree": "硕士", "total_work_years": 3},
    }


def _policy(must_count: int) -> dict:
    criteria = [
        {
            "criterion_id": f"CRT-{i}",
            "name": f"要求{i}",
            "dimension": "capability",
            "level": "must",
            "verification_methods": ["resume"],
        }
        for i in range(must_count)
    ]
    return {"criteria": criteria, "hard_filter_ids": [], "red_line_ids": []}


def test_tiering_outlier_anchor_and_t3_boundaries():
    # 1 superstar (core=7) + 4 strong peers (core=5) + 1 weak clean (core=2)
    # + 1 mismatch=1 (陈成) + 1 unconfirmed hard (邓思思) + 1 fail
    recs = [
        _cand("C1", "潘泽政", core=7),
        _cand("C2", "贾富建", core=5),
        _cand("C3", "韩婉青", core=5),
        _cand("C4", "江瑶", core=5),
        _cand("C5", "徐海贵", core=5),
        _cand("C6", "吴嘉琪", core=2),
        _cand(
            "C7",
            "陈成",
            core=4,
            mismatch=1,
            tag_statuses=[{"name": "2年以上相关工作经验", "status": "not_satisfied"}],
        ),
        _cand(
            "C8",
            "邓思思",
            core=5,
            unconf_hard=1,
            hard_items=[{"name": "3年经验", "status": "unknown"}],
        ),
    ]
    rejected = [{"candidate_id": "R1", "name": "本科淘汰", "decision": "fail", "fail_reasons": []}]
    info = assign_candidate_tiers(recs, rejected, policy_snapshot=_policy(8))

    assert info["tier_mode"] == "deterministic_v1"
    # anchor uses 2nd highest (5) because 7-5 >= 2; min_abs = ceil(8*0.5) = 4
    assert info["tier_meta"]["anchor"] == 5
    assert info["tier_meta"]["t1_threshold"] == 4
    assert info["tiers"]["T1"] == ["C1", "C2", "C3", "C4", "C5"]
    assert info["tiers"]["T2"] == ["C6"]
    assert info["tiers"]["T3"] == ["C7", "C8"]
    assert info["tiers"]["REJECTED"] == ["R1"]
    # Rejected never gets pulled into T3
    assert rejected[0]["final_tier"] == "REJECTED"
    # T3 highlights are concise and jargon-free
    hl_by_name = {h["name"]: h["highlight"] for h in info["t3_highlights"]}
    assert "2年以上相关工作经验" in hl_by_name["陈成"]
    assert "3年经验" in hl_by_name["邓思思"]
    assert "mismatch" not in str(hl_by_name)
    assert "must" not in str(hl_by_name)


def test_tiering_allows_empty_t1_when_all_below_half():
    recs = [
        _cand("C1", "甲", core=2),
        _cand("C2", "乙", core=1),
    ]
    info = assign_candidate_tiers(recs, [], policy_snapshot=_policy(8))
    assert info["tiers"]["T1"] == []
    assert info["tiers"]["T2"] == ["C1", "C2"]


def test_next_tier_batch_adaptive_pagination_and_legacy_fallback(tmp_path: Path):
    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    owner = "owner:1"
    req = repo.create(owner, {"fields": {"position_title": "医学联络官"}})
    rid = req["request_id"]

    # 9 in T1 (>8 -> compact, page size 5), 2 in T2 (full), 1 in T3 (full)
    ranking = []
    for i in range(1, 10):
        c = _cand(f"T1-{i}", f"优先{i}", core=7)
        c["final_tier"] = "T1"
        c["base_tier"] = "T1"
        ranking.append(c)
    for i in range(1, 3):
        c = _cand(f"T2-{i}", f"备选{i}", core=3)
        c["final_tier"] = "T2"
        c["base_tier"] = "T2"
        ranking.append(c)
    c3 = _cand("T3-1", "陈成", core=4, mismatch=1)
    c3["final_tier"] = "T3"
    c3["base_tier"] = "T3"
    c3["tier_highlight"] = "经验差1年，核心能力匹配"
    ranking.append(c3)

    repo.set_recommendations_for_owner(owner, rid, ranking, resume_count=12)
    stored = repo.get_for_owner(owner, rid)
    payload = dict(stored["request"])
    payload["screening_summary"] = {
        "evaluated_count": 12,
        "pass_count": 12,
        "reject_count": 0,
        "tier_mode": "deterministic_v1",
        "tier_counts": {"T1": 9, "T2": 2, "T3": 1, "REJECTED": 0},
        "t3_highlights": [{"candidate_id": "T3-1", "name": "陈成", "highlight": "经验差1年，核心能力匹配"}],
    }
    repo.update_for_owner(owner, rid, request=payload, status="CANDIDATES_READY")

    b1, v1 = repo.next_tier_batch(owner, rid)
    assert len(b1) == 5 and v1["tier"] == "T1" and v1["display_mode"] == "compact"
    assert v1["page"] == 1 and v1["total_pages"] == 2 and v1["has_more_in_tier"] is True

    # Direct jump to T3 works without consuming T1 page 2
    b_t3, v_t3 = repo.next_tier_batch(owner, rid, target_tier="T3")
    assert [x["candidate_id"] for x in b_t3] == ["T3-1"] and v_t3["display_mode"] == "full"

    # Revisiting T3 shows it again cleanly
    b_t3_again, v_t3_again = repo.next_tier_batch(owner, rid, target_tier="T3")
    assert [x["candidate_id"] for x in b_t3_again] == ["T3-1"] and v_t3_again["revisit"] is True

    # Continue next unseen batch -> T1 page 2 (4 remaining)
    b2, v2 = repo.next_tier_batch(owner, rid)
    assert len(b2) == 4 and v2["tier"] == "T1" and v2["page"] == 2 and v2["has_more_in_tier"] is False

    # Next -> T2 (2 candidates, full)
    b3, v3 = repo.next_tier_batch(owner, rid)
    assert len(b3) == 2 and v3["tier"] == "T2" and v3["display_mode"] == "full"

    # Exhausted -> WAITING_HR_SOURCING
    b4, _ = repo.next_tier_batch(owner, rid)
    assert b4 == []
    assert repo.get_for_owner(owner, rid)["status"] == "WAITING_HR_SOURCING"

    # Legacy request without tier_mode falls back to fixed 3-per-batch
    legacy_req = repo.create(owner, {"fields": {"position_title": "旧岗位"}})
    lrid = legacy_req["request_id"]
    legacy_ranking = [{"candidate_id": f"L-{i}", "name": f"旧{i}", "decision": "pass"} for i in range(5)]
    repo.set_recommendations_for_owner(owner, lrid, legacy_ranking, resume_count=5)
    lb, lv = repo.next_tier_batch(owner, lrid)
    assert len(lb) == 3 and lv == {}


def test_renderer_tier_explanation_compact_and_notable_badges():
    summary = {
        "evaluated_count": 10,
        "pass_count": 8,
        "reject_count": 2,
        "tier_mode": "deterministic_v1",
        "tier_counts": {"T1": 5, "T2": 2, "T3": 1, "REJECTED": 2},
        "t3_highlights": [{"candidate_id": "T3-1", "name": "陈成", "highlight": "经验不足，核心能力匹配"}],
    }
    overview = render_screening_overview("医学经理", summary)
    assert "**优先推荐 5 人**" in overview
    assert "**特例潜力 1 人**" in overview
    assert "不再强排名次" not in overview
    assert "低匹配" not in overview

    batch = [_cand(f"T1-{i}", f"候选{i}", core=5) for i in range(1, 6)]
    for b in batch:
        b["final_tier"] = "T1"
    request = {"position_title": "医学经理", "request": {"screening_summary": summary}}
    view = {"tier_mode": "deterministic_v1", "tier": "T1", "display_mode": "compact", "page": 1, "total_pages": 1, "tier_total": 5}
    # First screen omits duplicate 全局梯队地图 but keeps 特例潜力直达.
    md = render_candidate_batch(request, batch, include_overview=True, tier_view=view)
    assert "全局梯队地图" not in md
    assert "陈成" in md
    assert "①" in md and "⑤" in md
    # Paged / follow-up screen displays 全局梯队地图.
    md_paged = render_candidate_batch(request, batch, include_overview=False, tier_view=view)
    assert "全局梯队地图" in md_paged

    # Legacy overview unchanged when tier_mode is absent
    legacy_ov = render_screening_overview("旧岗位", {"evaluated_count": 3, "ready_count": 3, "needs_verification_count": 0, "reject_count": 0})
    assert "直接推荐 **3** 人" in legacy_ov
    assert "全局梯队地图" not in legacy_ov

    # Notable sync uses tier badges for tiered candidates and falls back for legacy
    t1_item = _cand("C1", "潘泽政", core=7)
    t1_item["final_tier"] = "T1"
    legacy_item = _cand("C2", "旧候选", core=5)
    _, records = build_screening_result_records(
        {"request_id": "REQ-1", "position_title": "医学经理", "owner_staff_id": "u1"},
        {"recommendations": [t1_item, legacy_item], "rejected_candidates": []},
        screened_at="2026-12-30 10:00:00",
    )
    assert records[0]["推荐结论"] == TIER_BADGES["T1"]
    assert records[1]["推荐结论"] == "✅ 直接推荐"


def test_workflow_selection_ordinal_accepts_1_to_8():
    class FakeAnalyzer:
        def __init__(self, ordinal):
            self._ordinal = ordinal

        def _call(self, _prompt):
            return {"intent": "select", "selection_ordinal": self._ordinal, "selection_name": "", "delete_current": False}

    for n in (1, 5, 8):
        sem = _classify_intent_semantic(FakeAnalyzer(n), f"选第{n}个", "REVIEWING_CANDIDATES", "岗位")
        assert sem["selection_ordinal"] == n
        idx, _ = _selection_reference(f"选第{n}个", sem)
        assert idx == n - 1
    for bad in (0, 9):
        sem = _classify_intent_semantic(FakeAnalyzer(bad), f"选第{bad}个", "REVIEWING_CANDIDATES", "岗位")
        assert sem["selection_ordinal"] is None


def test_llm_refine_guardrails_anonymization_and_fallback():
    captured_payload: dict = {}

    class FakeModel:
        def __init__(self, response=None, fail=False):
            self._response = response
            self._fail = fail

        def generate(self, task, payload, schema, *, timeout_seconds=30.0):
            captured_payload["payload"] = payload
            if self._fail:
                raise RuntimeError("boom")
            return self._response

    recs = [
        _cand("T1-1", "张三", core=6),
        _cand("T1-2", "李四", core=6),
        _cand("T1-3", "王五", core=6),
        _cand("T1-4", "赵六", core=6),
        _cand("T1-5", "钱七", core=6),
        _cand("T2-1", "孙八", core=3),
        _cand("T3-1", "陈成", core=4, mismatch=1),
    ]
    rejected = [{"candidate_id": "R1", "name": "淘汰者", "decision": "fail"}]

    # 1. Valid demote + valid promote + sensitive reason blocked + 40% cap (floor(6*0.4)=2)
    resp = {
        "items": [
            {"code": "C01", "action": "keep", "role_tag": "临床遗传解读", "reason": "核心对口"},
            {"code": "C02", "action": "demote_to_t2", "role_tag": "纯后台开发", "reason": "偏向纯后台，缺少临床交付"},
            {"code": "C03", "action": "demote_to_t2", "role_tag": "偏实验岗", "reason": "年龄偏大不适合"},  # sensitive -> blocked
            {"code": "C06", "action": "promote_to_t1", "role_tag": "多组学骨干", "reason": "核心交付成果极度对口"},
            {"code": "C04", "action": "demote_to_t2", "role_tag": "通用分析", "reason": "超40%上限应拦截"},  # over cap -> blocked
        ]
    }
    info = assign_candidate_tiers(
        recs, rejected, policy_snapshot=_policy(8), model=FakeModel(resp), position_title="医学经理", llm_refine=True
    )
    assert info["tier_mode"] == "hybrid_v1"
    # Verify PII (real names) never sent to model
    sent_text = str(captured_payload["payload"])
    for real_name in ("张三", "李四", "陈成", "淘汰者"):
        assert real_name not in sent_text
    assert info["tier_meta"]["llm_refine"]["applied"] == 2
    assert recs[1]["final_tier"] == "T2" and recs[1]["tier_adjusted"] is True
    assert recs[2]["final_tier"] == "T1" and recs[2]["tier_adjusted"] is False  # sensitive blocked
    assert recs[3]["final_tier"] == "T1" and recs[3]["tier_adjusted"] is False  # 40% cap blocked
    assert recs[5]["final_tier"] == "T1" and recs[5]["tier_adjusted"] is True
    assert recs[0]["tier_role_tag"] == "临床遗传解读"
    # T3 and REJECTED locked
    assert recs[6]["final_tier"] == "T3"
    assert rejected[0]["final_tier"] == "REJECTED"

    # 2. Exception from model falls back cleanly to deterministic_v1
    info_fb = assign_candidate_tiers(
        recs, rejected, policy_snapshot=_policy(8), model=FakeModel(fail=True), position_title="医学经理", llm_refine=True
    )
    assert info_fb["tier_mode"] == "deterministic_v1"
    assert info_fb["tier_meta"]["llm_refine"]["status"].startswith("fallback:")


def test_preferred_python_compensation_and_llm_max_2_must_gap():
    # Policy has 8 must criteria -> min_abs=4; top clean score=6 -> anchor=6, t1_threshold=5
    c_top = _cand("P1", "标杆", core=6)
    c_comp = _cand("P2", "补位选手", core=4)
    c_comp["preference_signals"] = [
        {"item": "临床报告解读经验优先", "evidence": "3年报告解读经验"},
        {"item": "多组学平台优先", "evidence": "熟悉单细胞测序"},
    ]
    c_only_1pref = _cand("P3", "单强优先差2", core=3)
    c_only_1pref["preference_signals"] = [
        {"item": "2~3年及以上临床基因检测报告解读经验优先", "evidence": "29个月临床报告解读"},
    ]
    c_gap3 = _cand("P4", "差3个must", core=2)
    c_gap3["preference_signals"] = [
        {"item": "2~3年及以上临床基因检测报告解读经验优先", "evidence": "29个月临床报告解读"},
    ]
    c_t3 = _cand("P5", "有实锤反证", core=5, mismatch=1)
    c_t3["preference_signals"] = [
        {"item": "优1", "evidence": "证据1"},
        {"item": "优2", "evidence": "证据2"},
    ]
    rej = [{"candidate_id": "R1", "name": "硬门槛失败", "decision": "fail", "preference_signals": [{"item": "优1"}, {"item": "优2"}]}]

    # 1. Pure Python: 4 must + 2 preferred compensates 1 must gap into base T1; T3 & REJECTED never lifted
    det = assign_candidate_tiers([c_top, c_comp, c_only_1pref, c_gap3, c_t3], rej, policy_snapshot=_policy(8), llm_refine=False)
    assert c_comp["base_tier"] == "T1" and c_comp["final_tier"] == "T1"
    assert c_only_1pref["base_tier"] == "T2"
    assert c_gap3["base_tier"] == "T2"
    assert c_t3["base_tier"] == "T3" and c_t3["final_tier"] == "T3"
    assert rej[0]["final_tier"] == "REJECTED"
    assert det["tiers"]["T1"] == ["P1", "P2"]

    # 2. LLM refine triggers even when len(base T1) == 2 (because T2 has preferred candidate within 2 must gap)
    seen_payload: dict = {}

    class PrefModel:
        def generate(self, task, payload, schema, *, timeout_seconds=30.0):
            seen_payload["data"] = payload
            return {
                "items": [
                    {"code": "C03", "action": "promote_to_t1", "role_tag": "临床遗传解读", "reason": "命中高含金量报告解读优先项"},
                    {"code": "C04", "action": "promote_to_t1", "role_tag": "报告解读相关", "reason": "试图提拔差3个must的候选人"},
                ]
            }

    hyb = assign_candidate_tiers(
        [c_top, c_comp, c_only_1pref, c_gap3, c_t3],
        rej,
        policy_snapshot=_policy(8),
        model=PrefModel(),
        position_title="医学联络官",
        llm_refine=True,
    )
    assert hyb["tier_mode"] == "hybrid_v1"
    # preferred_matches must be included in anonymized payload
    p3_card = next(x for x in seen_payload["data"]["candidates"] if x["code"] == "C03")
    assert p3_card["preferred_matches"] and "临床基因检测报告解读" in p3_card["preferred_matches"][0]["item"]
    # Gap == 2 allowed; Gap == 3 blocked by Python guardrail
    assert c_only_1pref["final_tier"] == "T1" and c_only_1pref["tier_adjusted"] is True
    assert "报告解读" in c_only_1pref["tier_adjustment_reason"]
    assert c_gap3["final_tier"] == "T2" and c_gap3["tier_adjusted"] is False
    # T3 and REJECTED locked
    assert c_t3["final_tier"] == "T3"
    assert rej[0]["final_tier"] == "REJECTED"


def test_agent_ordinals_1_to_8_and_fast_tier_commands():
    from rn.agent.runtime import _FAST_SELECT_COMMANDS, _FAST_TIER_COMMANDS
    from rn.agent.tools import _parse_ordinal_ref

    for n, cn, circled in zip(range(1, 9), "一二三四五六七八", "①②③④⑤⑥⑦⑧"):
        assert _parse_ordinal_ref(str(n)) == n - 1
        assert _parse_ordinal_ref(f"第{n}个") == n - 1
        assert _parse_ordinal_ref(f"第{cn}位") == n - 1
        assert _parse_ordinal_ref(circled) == n - 1
        assert _FAST_SELECT_COMMANDS[f"选第{n}个"] == str(n)
        assert _FAST_SELECT_COMMANDS[f"第{cn}个"] == str(n)
    assert _parse_ordinal_ref("9") is None
    assert _FAST_TIER_COMMANDS["看特例潜力"] == "T3"
    assert _FAST_TIER_COMMANDS["看达标备选"] == "T2"
    assert _FAST_TIER_COMMANDS["看优先推荐"] == "T1"


def test_next_tier_batch_empty_tier_and_multipage_revisit(tmp_path: Path):
    from rn.agent.renderer import render_candidate_batch

    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    owner = "dingtalk:alice"
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员"}})
    rid = row["request_id"]
    recs = [{**_cand(f"T1-{i}", f"候选{i}", core=6), "final_tier": "T1", "recommendation_order": i} for i in range(1, 10)]
    repo.set_recommendations_for_owner(owner, rid, recs, resume_count=9)
    stored = repo.get_for_owner(owner, rid)
    payload = dict(stored["request"])
    payload["screening_summary"] = {
        "evaluated_count": 9,
        "pass_count": 9,
        "reject_count": 0,
        "tier_mode": "hybrid_v1",
        "tier_counts": {"T1": 9, "T2": 0, "T3": 0, "REJECTED": 0},
        "t3_highlights": [],
    }
    repo.update_for_owner(owner, rid, request=payload, status="CANDIDATES_READY")

    # 1. Explicit request for empty T3 does NOT mark request WAITING_HR_SOURCING
    empty_batch, empty_view = repo.next_tier_batch(owner, rid, target_tier="T3")
    assert empty_batch == []
    assert empty_view["empty_tier"] is True
    assert empty_view["tier"] == "T3"
    after_empty = repo.get_for_owner(owner, rid)
    assert after_empty["status"] != "WAITING_HR_SOURCING"
    md = render_candidate_batch(after_empty, empty_batch, tier_view=empty_view)
    assert "暂无「特例潜力」候选人" in md
    assert "全部推荐完" not in md

    # 2. First pass through 9 T1 items: page 1 (5) -> page 2 (4)
    p1, v1 = repo.next_tier_batch(owner, rid, target_tier="T1")
    assert len(p1) == 5 and v1["page"] == 1 and v1["total_pages"] == 2
    p2, v2 = repo.next_tier_batch(owner, rid, target_tier="T1")
    assert len(p2) == 4 and v2["page"] == 2 and v2["total_pages"] == 2

    # 3. Revisiting T1 cycles page 2 -> page 1 -> page 2 instead of sticking on page 1
    r1, rv1 = repo.next_tier_batch(owner, rid, target_tier="T1")
    assert len(r1) == 5 and rv1["revisit"] is True and rv1["page"] == 1
    r2, rv2 = repo.next_tier_batch(owner, rid, target_tier="T1")
    assert len(r2) == 4 and rv2["revisit"] is True and rv2["page"] == 2


def test_intake_pool_limit_floor_is_30(tmp_path: Path, monkeypatch):
    from rn.resume_screening.decision.screening_v5 import HiringDecisionScreeningService

    monkeypatch.setenv("RECRUITER_SCREEN_POOL_LIMIT", "12")
    monkeypatch.delenv("RECRUITER_INTAKE_POOL_LIMIT", raising=False)
    intake_svc = HiringDecisionScreeningService(
        resume_repo=object(), profile_repo=object(), jd_repo=object(), intake_source=object(), run_root=tmp_path
    )
    assert intake_svc.pool_limit == 30

    monkeypatch.setenv("RECRUITER_INTAKE_POOL_LIMIT", "25")
    override_svc = HiringDecisionScreeningService(
        resume_repo=object(), profile_repo=object(), jd_repo=object(), intake_source=object(), run_root=tmp_path
    )
    assert override_svc.pool_limit == 25

    legacy_svc = HiringDecisionScreeningService(
        resume_repo=object(), profile_repo=object(), jd_repo=object(), intake_source=None, run_root=tmp_path
    )
    assert legacy_svc.pool_limit == 12


def test_from_waiting_rescreen_syncs_full_pool_and_retry_preserves_tiers(tmp_path: Path):
    from rn.agent.tools import RecruiterToolKit
    from rn.resume_screening.decision.policy_registry import PolicyRegistry

    synced_payloads: list[dict] = []

    class _CaptureWriter:
        enabled = True

        def write_screening_result(self, request, result, *, notable_links=None):
            synced_payloads.append(result)
            return {"written": len(result.get("recommendations") or []), "deleted": 0, "sheet_name": "筛选结果-HRSSC专员", "sheet_id": "S1"}

    class _FakeScreening:
        def __init__(self, payload):
            self._payload = payload

        def screen_request(self, req, retry_only=None):
            return self._payload

    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    owner = "dingtalk:alice"
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员", "position_id": 1}})
    rid = row["request_id"]
    c1 = {**_cand("C1", "老候选1", core=6), "final_tier": "T1", "recommendation_order": 1}
    c2 = {**_cand("C2", "新候选2", core=5), "final_tier": "T3", "tier_highlight": "差1项", "recommendation_order": 2}
    repo.set_recommendations_for_owner(owner, rid, [c1], resume_count=1)
    repo.next_tier_batch(owner, rid)  # marks C1 as seen
    repo.update_for_owner(owner, rid, status="WAITING_HR_SOURCING")

    full_result = {
        "recommendations": [c1, c2],
        "rejected_candidates": [],
        "resume_count": 2,
        "evaluated_count": 2,
        "pass_count": 2,
        "reject_count": 0,
        "technical_failure_count": 0,
        "tier_mode": "hybrid_v1",
        "tiers": {"T1": ["C1"], "T2": [], "T3": ["C2"], "REJECTED": []},
        "tier_counts": {"T1": 1, "T2": 0, "T3": 1, "REJECTED": 0},
        "t3_highlights": [{"candidate_id": "C2", "name": "新候选2", "highlight": "差1项"}],
    }
    tk = RecruiterToolKit(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=_FakeScreening(full_result),
        screening_notable_writer=_CaptureWriter(),
    )
    se: dict = {}
    out = tk._start_screening(owner=owner, request_id=rid, side_effects=se)
    assert out["screening_summary"]["evaluated_count"] == 2
    assert out["screening_summary"]["tier_counts"] == {"T1": 1, "T2": 0, "T3": 1, "LOW": 0, "REJECTED": 0}
    assert [c["name"] for c in out["shown_candidates"]] == ["新候选2"]
    assert len(synced_payloads[-1]["recommendations"]) == 2

    # Retry preserves tier_mode/tier_counts and re-syncs Notable
    repo.update_for_owner(
        owner,
        rid,
        request={**repo.get_for_owner(owner, rid)["request"], "pending_evaluations": [{"candidate_id": "C3", "source_resume_ref": "r3", "attempts": 1}]},
        status="EVALUATION_PENDING",
    )
    c3 = {**_cand("C3", "重试候选3", core=6), "final_tier": "T2", "recommendation_order": 3}
    tk.screening = _FakeScreening({
        "recommendations": [c3],
        "rejected_candidates": [],
        "attempted_candidate_ids": ["C3"],
        "resume_count": 3,
        "reject_count": 0,
        "failures": [],
    })
    retry_out = tk._retry_pending_evaluations(owner=owner, side_effects={}, request_id=rid)
    assert retry_out["screening_summary"]["tier_mode"] == "hybrid_v1"
    assert retry_out["screening_summary"]["tier_counts"]["T2"] == 1
    assert len(synced_payloads) == 2
    assert {r["candidate_id"] for r in synced_payloads[-1]["recommendations"]} == {"C1", "C2", "C3"}


def test_estimate_total_must_excludes_qualification_and_red_lines():
    from rn.resume_screening.decision.tiering import _estimate_total_must

    policy = {
        "hard_filter_ids": ["H1", "H2"],
        "red_line_ids": ["R1"],
        "criteria": [
            {"criterion_id": "H1", "dimension": "qualification", "level": "must", "verification_methods": ["resume"]},
            {"criterion_id": "H2", "dimension": "experience", "level": "must", "verification_methods": ["resume"]},
            {"criterion_id": "C1", "dimension": "capability", "level": "must", "verification_methods": ["resume"]},
            {"criterion_id": "R1", "dimension": "capability", "level": "must", "verification_methods": ["resume"]},
        ],
    }
    assert _estimate_total_must([], policy) == 2


def test_selected_status_allows_get_tier_and_next_candidates(tmp_path: Path):
    from rn.agent.tools import RecruiterToolKit
    from rn.resume_screening.decision.policy_registry import PolicyRegistry

    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    owner = "dingtalk:alice"
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员"}})
    rid = row["request_id"]
    c1 = {**_cand("C1", "甲", core=6), "final_tier": "T1", "recommendation_order": 1}
    c2 = {**_cand("C2", "乙", core=4), "final_tier": "T2", "recommendation_order": 2}
    repo.set_recommendations_for_owner(owner, rid, [c1, c2], resume_count=2)
    repo.next_tier_batch(owner, rid)
    repo.select_candidate(owner, rid, "C1")

    tk = RecruiterToolKit(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=object(),
    )
    tier_out = tk._get_tier_candidates(owner=owner, side_effects={}, tier="T2", request_id="")
    assert "error" not in tier_out
    assert [c["name"] for c in tier_out["shown_candidates"]] == ["乙"]

    next_out = tk._get_next_candidates(owner=owner, side_effects={}, request_id="")
    assert "error" not in next_out


def test_low_tier_and_t3_threshold_hardening(tmp_path: Path):
    from rn.agent.renderer import _tier_map_block, render_screening_overview
    from rn.notable_sync.screening_sync import build_screening_result_records

    # total_must = 8 -> min_abs = 4, t3_min_core = max(1, 4 - 1) = 3
    recs = [
        _cand("T1-A", "强匹配A", core=6),
        _cand("T1-B", "强匹配B", core=5),
        {**_cand("T2-A", "达标A", core=3), "preference_signals": [{"item": "强优先经验", "evidence": "有实操经验"}]},
        # Eligible T3: core=3 >= t3_min_core(3), mismatch=1
        _cand("T3-OK", "特例合格", core=3, mismatch=1),
        # LOW: mismatch >= 2 (must never enter T2 or T3)
        _cand("LOW-M2", "两项不符", core=5, mismatch=2),
        # LOW: mismatch >= 2 AND unconf_hard >= 1 (must never sneak into T3 via `or`)
        _cand("LOW-M2U1", "两项不符且待核", core=5, mismatch=2, unconf_hard=1),
        # LOW: core=2 < t3_min_core(3) with mismatch=1 (must not enter T3 or t3_highlights)
        _cand("LOW-C2M1", "低核单项不符", core=2, mismatch=1),
        # LOW: core=1 < t3_min_core(3) with unconf_hard=1
        _cand("LOW-C1U1", "低核硬条件待核", core=1, unconf_hard=1),
        # LOW: clean but core=0 when total_must > 0
        _cand("LOW-C0", "零核心命中", core=0),
    ]
    rejected = [{"candidate_id": "REJ-1", "name": "硬淘汰1", "decision": "fail", "fail_reasons": []}]

    sent_codes: list[int] = []

    class _SpyModel:
        def generate(self, task, payload, schema, timeout_seconds=30.0):
            sent_codes.append(len(payload["candidates"]))
            return {"items": []}

    info = assign_candidate_tiers(
        recs,
        rejected,
        policy_snapshot=_policy(8),
        model=_SpyModel(),
        llm_refine=True,
    )
    assert info["tier_meta"]["t3_min_core"] == 3
    assert info["tiers"]["T1"] == ["T1-A", "T1-B"]
    assert info["tiers"]["T2"] == ["T2-A"]
    assert info["tiers"]["T3"] == ["T3-OK"]
    assert set(info["tiers"]["LOW"]) == {"LOW-M2", "LOW-M2U1", "LOW-C2M1", "LOW-C1U1", "LOW-C0"}
    assert info["tiers"]["REJECTED"] == ["REJ-1"]
    assert [h["candidate_id"] for h in info["t3_highlights"]] == ["T3-OK"]
    # LLM refine only receives clean T1 + T2 items (3 candidates), never LOW
    assert sent_codes == [3]

    # Notable sync sorts T1 -> T2 -> T3 -> LOW -> REJECTED and badges LOW
    result_payload = {
        "recommendations": list(reversed(recs)),
        "rejected_candidates": rejected,
        "tier_mode": info["tier_mode"],
        "tier_counts": info["tier_counts"],
    }
    _, rows = build_screening_result_records(
        {"request_id": "REQ-LOW", "position_title": "测试岗", "owner_staff_id": "dingtalk:u1"},
        result_payload,
    )
    conclusions = [r["推荐结论"] for r in rows]
    assert conclusions[0] == "🏆 第一梯队·优先推荐"
    assert conclusions[2] == "👍 第二梯队·达标备选"
    assert conclusions[3] == "💡 特例潜力"
    assert conclusions[4:9] == ["📎 低匹配"] * 5
    assert conclusions[-1] == "❌ 硬门槛未通过"

    # Renderer shows 低匹配 only when LOW > 0
    summary_with_low = {
        "evaluated_count": 10,
        "reject_count": 1,
        "tier_mode": "deterministic_v1",
        "tier_counts": info["tier_counts"],
        "t3_highlights": info["t3_highlights"],
    }
    overview_with_low = render_screening_overview("测试岗", summary_with_low)
    assert "**低匹配 5 人**" in overview_with_low
    assert "低匹配 5 人" in _tier_map_block(summary_with_low, "T1")

    summary_no_low = {
        **summary_with_low,
        "tier_counts": {**info["tier_counts"], "LOW": 0},
    }
    assert "低匹配" not in render_screening_overview("测试岗", summary_no_low)
    assert "低匹配" not in _tier_map_block(summary_no_low, "T1")

    # Only-LOW ranking transitions cleanly to WAITING_HR_SOURCING instead of recommending LOW
    repo = HiringRequestRepository(tmp_path / "low_only.sqlite3")
    owner = "dingtalk:bob"
    req = repo.create(owner, {"fields": {"position_title": "测试岗"}})
    rid = req["request_id"]
    low_only = [{**_cand("L1", "低匹配甲", core=1, mismatch=2), "final_tier": "LOW", "recommendation_order": 1}]
    repo.set_recommendations_for_owner(owner, rid, low_only, resume_count=1)
    batch, tier_view = repo.next_tier_batch(owner, rid)
    assert batch == []
    assert tier_view["tier"] == "DONE"
    assert repo.get_for_owner(owner, rid)["status"] == "WAITING_HR_SOURCING"


def test_overview_tier_guidance_with_and_without_hard_filters():
    # With hard filters
    summary_hard = {
        "evaluated_count": 12,
        "reject_count": 0,
        "tier_mode": "deterministic_v1",
        "tier_counts": {"T1": 4, "T2": 5, "T3": 2, "LOW": 1, "REJECTED": 0},
        "hard_filter_names": ["本科及以上", "医学相关专业"],
    }
    ov_hard = render_screening_overview("感染学科方向产品经理", summary_hard)
    assert "先过硬门槛（本科及以上、医学相关专业），再按核心要求匹配度分档：" in ov_hard
    assert "· 🏆 **优先推荐 4 人**：硬门槛全过，核心要求命中最高" in ov_hard
    assert "· 👍 **达标备选 5 人**：硬门槛全过，无硬伤，可备选" in ov_hard
    assert "· 💡 **特例潜力 2 人**：核心能力强，但有 1 项差距或待核实" in ov_hard
    assert "· 📎 **低匹配 1 人**：命中较少或多项不符（完整名单见多维表）" in ov_hard
    assert "未通过" not in ov_hard

    # Without hard filters (empty list preserved)
    summary_no_hard = {
        "evaluated_count": 14,
        "reject_count": 0,
        "tier_mode": "deterministic_v1",
        "tier_counts": {"T1": 7, "T2": 7, "T3": 0, "LOW": 0, "REJECTED": 0},
        "hard_filter_names": [],
    }
    ov_no_hard = render_screening_overview("HRSSC专员", summary_no_hard)
    assert "本岗无硬门槛，按岗位核心要求匹配度分档：" in ov_no_hard
    assert "硬门槛全过" not in ov_no_hard
    assert "特例潜力" not in ov_no_hard
    assert "低匹配" not in ov_no_hard

    # Card link uses 查看个人简历
    md = render_candidate_batch(
        {"position_title": "HRSSC专员", "request": {"screening_summary": summary_no_hard}},
        [{**_cand("C1", "甲", core=5), "final_tier": "T1"}],
        download_links={"C1": "https://dl.example.test/r1"},
        include_overview=True,
        tier_view={"tier_mode": "deterministic_v1", "tier": "T1", "display_mode": "full", "page": 1, "total_pages": 1, "tier_total": 1},
    )
    assert "[查看个人简历](https://dl.example.test/r1)" in md
    assert "[下载个人简历]" not in md


def test_sparse_must_role_uses_all_tags_without_double_counting_preferred():
    # Simulate a responsibility-heavy role: only 2 must tags, 10 total applicable tags
    sparse_recs = [
        _cand("S1", "高匹配A", core=2, matched=8, total=10),
        _cand("S2", "高匹配B", core=2, matched=7, total=10),
        {**_cand("S3", "中匹配C", core=2, matched=5, total=10), "preference_signals": [{"item": "p1"}, {"item": "p2"}]},
        _cand("S4", "低中匹配D", core=1, matched=4, total=10),
    ]
    sparse_info = assign_candidate_tiers(sparse_recs, [], policy_snapshot=_policy(2), llm_refine=False)
    assert sparse_info["tier_meta"]["score_basis"] == "all_tags"
    assert sparse_info["tier_meta"]["pure_must_total"] == 2
    assert sparse_info["tiers"]["T1"] == ["S1", "S2"]
    assert sparse_info["tiers"]["T2"] == ["S3", "S4"]

    # Rich must role (>= 3 must criteria) keeps core_must scoring
    rich_recs = [
        _cand("R1", "核心A", core=4, matched=6, total=10),
        _cand("R2", "核心B", core=3, matched=5, total=10),
        _cand("R3", "核心C", core=1, matched=4, total=10),
    ]
    rich_info = assign_candidate_tiers(rich_recs, [], policy_snapshot=_policy(4), llm_refine=False)
    assert rich_info["tier_meta"]["score_basis"] == "core_must"
    assert rich_info["tiers"]["T1"] == ["R1", "R2"]
    assert rich_info["tiers"]["T2"] == ["R3"]
