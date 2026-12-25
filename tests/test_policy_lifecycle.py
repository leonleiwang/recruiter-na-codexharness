"""Unit and integration tests for PolicyRegistry extensions and PolicyLifecycleService."""
from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import pytest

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
from rn.policy_lifecycle import (
    PolicyLifecycleService,
    build_policy_human_view,
    extract_jd_from_file,
    is_policy_admin_allowed,
    parse_notable_status,
)
from rn.resume_screening.decision.policy_registry import PolicyRegistry, PolicyRoute

_REAL_STORE = ROOT / "knowledge" / "recruiting" / "policies" / "store"


def _load_real_template_bundle(policy_id: str = "POL-HRSSC-SPEC") -> dict[str, Any]:
    """Load real archived Policy 2.0 (draft, jd_ir, validation) as a valid test template."""
    ver = parse_strict_json((_REAL_STORE / policy_id / "versions" / "0001.json").read_bytes())
    approval_id = ver["approval"]["approval_id"]
    inputs = parse_strict_json((_REAL_STORE / policy_id / "review_inputs" / f"{approval_id}.json").read_bytes())
    return copy.deepcopy(inputs)


def _make_fake_builder(*, with_blocking_issue: bool = False, role_id_override: str | None = None):
    template = _load_real_template_bundle("POL-HRSSC-SPEC")

    def _fake_build(
        jd_text: str,
        *,
        role_id: str,
        role_name: str,
        policy_id: str,
        base_version: int | None = None,
        model: Any = None,
        config: Any = None,
    ) -> dict[str, Any]:
        draft = copy.deepcopy(template["draft"])
        jd_ir = copy.deepcopy(template["jd_ir"])
        validation = copy.deepcopy(template["validation"])

        draft["policy_id"] = policy_id
        draft["role_id"] = role_id_override or role_id
        draft["role_name"] = role_name
        draft["base_version"] = base_version
        draft["draft_id"] = generate_opaque_id("DRF", [policy_id, base_version, role_name, utc_now_rfc3339()])
        if with_blocking_issue:
            issue = {
                "issue_id": generate_opaque_id("ISS", ["blocking-test", policy_id]),
                "kind": "ambiguous_requirement",
                "message": "原文未明确最低相关工作年限，请 HR 确认。",
                "severity": "blocking",
                "source_refs": [],
                "related_ids": [],
            }
            draft["issues"] = [*draft["issues"], issue]
        else:
            # Ensure the synthetic clean draft has zero blocking issues.
            ir_blocking_ids = {str(r["issue_id"]) for r in jd_ir["issues"] if r.get("severity") == "blocking"}
            jd_ir["issues"] = [
                {**r, "severity": "warning"} if str(r.get("issue_id")) in ir_blocking_ids else r
                for r in jd_ir["issues"]
            ]
            jd_ir["ir_sha256"] = sha256_json({k: v for k, v in jd_ir.items() if k != "ir_sha256"})
            draft["build_provenance"]["jd_ir_ref"]["ir_sha256"] = jd_ir["ir_sha256"]
            validation["jd_ir_ref"]["ir_sha256"] = jd_ir["ir_sha256"]
            draft["issues"] = [
                {**r, "severity": "warning"} if r.get("severity") == "blocking" else r
                for r in draft["issues"]
            ]
        draft["draft_sha256"] = compute_draft_hash(draft)
        validation["draft_sha256"] = draft["draft_sha256"]
        validation["issues_count"] = len(draft["issues"])
        counts = {"business": 0, "system": 0, "guidance": 0}
        for row in draft["issues"]:
            if row.get("severity") == "warning":
                counts["guidance"] += 1
            else:
                counts["business"] += 1
        validation["issue_counts"] = counts
        return {"draft": draft, "jd_ir": jd_ir, "validation": validation}

    return _fake_build


class _DummyModel:
    provider_id = "offline"
    model_id = "offline-test"
    model_version = "1.0"
    uses_network = False
    max_requests_per_generate = 1


def test_registry_active_filtering_similarity_and_save_roundtrip(tmp_path: Path):
    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    r_active = PolicyRoute(
        policy_id="POL-A",
        version=1,
        profile_ids=(),
        titles=("检验技术员（应届）",),
        retrieval_queries=("检验",),
        default_location="杭州",
        status="auto_active_pending_review",
    )
    r_disabled = PolicyRoute(
        policy_id="POL-B",
        version=1,
        profile_ids=(),
        titles=("检验技术员（社招）",),
        retrieval_queries=("检验",),
        status="disabled",
        hr_note="暂停招聘",
    )
    r_pending = PolicyRoute(
        policy_id="POL-C",
        version=None,
        profile_ids=(),
        titles=("算法工程师",),
        retrieval_queries=("算法",),
        status="pending_blocking_review",
        pending_draft_id="DRF-1234567890AB",
        blocking_issues_count=1,
    )
    reg.save_routes([r_active, r_disabled, r_pending])
    reg.reload()

    assert [r.policy_id for r in reg.routes()] == ["POL-A"]
    assert [r.policy_id for r in reg.routes(include_inactive=True)] == ["POL-A", "POL-B", "POL-C"]
    assert reg.find_route({"position_title": "检验技术员（社招）"}) is None
    assert reg.find_route({"position_title": "检验技术员（应届）"}) is not None

    matches = reg.find_similar_routes("检验技术员")
    assert [r.policy_id for _, r in matches] == ["POL-A", "POL-B"]
    assert all(kind == "similar" for kind, _ in matches)

    reloaded_b = reg.find_route_by_policy_id("POL-B")
    assert reloaded_b == r_disabled


def test_register_auto_publish_conflict_upgrade_and_create_new(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _make_fake_builder(with_blocking_issue=False))
    pushed: list[set[str]] = []
    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    svc = PolicyLifecycleService(registry=reg, notable_pusher=lambda ids: pushed.append(ids) or {"ok": True})

    res = svc.register_policy_from_jd(
        "岗位名称：HRSSC专员测试\n1. 本科及以上学历。",
        position_title="HRSSC专员测试",
        owner_staff_id="hr-001",
        model=_DummyModel(),
    )
    assert res["status"] == "PUBLISHED"
    assert res["version"] == 1
    assert res["route_status"] == "auto_active_pending_review"
    assert res["notable_status"] == "自动生效-待抽检"
    pid = res["policy_id"]
    assert pushed == [{pid}]

    # Frozen snapshot passes strict re-assembly validation & review.xlsx exists.
    resolved = reg.resolve({"position_title": "HRSSC专员测试"})
    assert resolved is not None
    assert resolved[1]["policy_id"] == pid
    assert (tmp_path / "store" / pid / "exports" / "v0001" / "review.xlsx").is_file()

    # Uploading same/similar title triggers conflict confirmation.
    conflict = svc.register_policy_from_jd(
        "岗位名称：HRSSC专员测试\n1. 本科及以上学历，2年经验。",
        position_title="HRSSC专员测试",
        owner_staff_id="hr-001",
        model=_DummyModel(),
    )
    assert conflict["status"] == "CONFLICT_CONFIRM_REQUIRED"
    assert conflict["existing_policies"][0]["policy_id"] == pid

    # Upgrade existing policy v1 -> v2.
    upgraded = svc.register_policy_from_jd(
        "岗位名称：HRSSC专员测试\n1. 本科及以上学历，2年经验。",
        position_title="HRSSC专员测试",
        owner_staff_id="hr-002",
        model=_DummyModel(),
        mode="upgrade",
        target_policy_id=pid,
    )
    assert upgraded["status"] == "PUBLISHED"
    assert upgraded["policy_id"] == pid
    assert upgraded["version"] == 2
    assert reg.store.list_versions(pid) == [1, 2]
    assert reg.store.load_snapshot(pid, version=2)["version"] == 2

    # Create new independent policy.
    created_new = svc.register_policy_from_jd(
        "岗位名称：HRSSC专员测试二\n1. 本科及以上学历。",
        position_title="HRSSC专员测试二",
        owner_staff_id="hr-001",
        model=_DummyModel(),
        mode="create_new",
    )
    assert created_new["status"] == "PUBLISHED"
    assert created_new["policy_id"] != pid


def test_blocking_issue_gates_activation_until_approved(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _make_fake_builder(with_blocking_issue=True))
    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    svc = PolicyLifecycleService(registry=reg, notable_pusher=lambda _ids: {"ok": True})

    res = svc.register_policy_from_jd(
        "岗位名称：数据分析师\n负责日常报表。",
        position_title="数据分析师",
        owner_staff_id="hr-001",
        model=_DummyModel(),
    )
    assert res["status"] == "PENDING_BLOCKING_REVIEW"
    assert res["notable_status"] == "待确认（有阻塞项）"
    assert len(res["blocking_issues"]) >= 1
    pid = res["policy_id"]

    # Must NOT be active for screening while blocking issues remain unresolved.
    assert reg.find_route({"position_title": "数据分析师"}) is None
    assert reg.store.list_versions(pid) == []

    # Approve/publish pending draft.
    pub = svc.publish_pending_policy(
        pid,
        owner_staff_id="hr-lead",
        resolution_reason="已确认年限要求按1年以上执行",
        source="dingtalk",
    )
    assert pub["status"] == "PUBLISHED"
    assert pub["version"] == 1
    assert pub["route_status"] == "active"
    assert reg.resolve({"position_title": "数据分析师"}) is not None


def test_adjust_registered_policy_revises_v1_to_v2_and_disable_enable(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _make_fake_builder(with_blocking_issue=False))
    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    svc = PolicyLifecycleService(registry=reg, notable_pusher=lambda _ids: {"ok": True})

    created = svc.register_policy_from_jd(
        "岗位名称：共享服务专员\n1. 本科及以上学历。",
        position_title="共享服务专员",
        owner_staff_id="hr-001",
        model=_DummyModel(),
    )
    pid = created["policy_id"]
    snap_v1 = reg.store.load_snapshot(pid, version=1)
    first_name = snap_v1["criteria"][0]["name"]
    second_name = snap_v1["criteria"][1]["name"] if len(snap_v1["criteria"]) > 1 else ""

    ops = [{"op": "set_bonus", "criterion": first_name}]
    if second_name:
        ops.append({"op": "set_hard", "criterion": second_name})
    adj = svc.adjust_registered_policy(
        pid,
        operations=ops,
        owner_staff_id="hr-002",
        reason="调整优先级以扩大初筛面",
    )
    assert adj["status"] == "PUBLISHED"
    assert adj["version"] == 2
    snap_v2 = reg.store.load_snapshot(pid, version=2)
    assert snap_v2["version"] == 2
    assert snap_v2["criteria"][0]["criterion_id"] not in snap_v2["hard_filter_ids"]
    if second_name:
        assert snap_v2["criteria"][1]["criterion_id"] in snap_v2["hard_filter_ids"]

    # Test disable / enable routing toggle.
    svc.update_policy_status_or_metadata(pid, status="disabled", owner_staff_id="hr-002")
    assert reg.find_route({"position_title": "共享服务专员"}) is None
    svc.update_policy_status_or_metadata(pid, status="active", owner_staff_id="hr-002")
    assert reg.find_route({"position_title": "共享服务专员"}) is not None


def test_extract_jd_from_file_and_helpers(tmp_path: Path, monkeypatch):
    good = tmp_path / "资深招聘专员JD.txt"
    good.write_text("负责核心技术岗位招聘，本科及以上学历。", encoding="utf-8")
    extracted = extract_jd_from_file(good, original_filename="资深招聘专员JD.txt")
    assert extracted["inferred_title"] == "资深招聘专员"
    assert "本科及以上" in extracted["text"]

    empty = tmp_path / "empty.txt"
    empty.write_text("   \n  ", encoding="utf-8")
    with pytest.raises(ValueError, match="读取失败|有效文本|空白"):
        extract_jd_from_file(empty)

    assert parse_notable_status("已复核") == "active"
    assert parse_notable_status("已生效") == "active"
    assert parse_notable_status("已停用") == "disabled"
    assert parse_notable_status("自动生效-待抽检") == "auto_active_pending_review"
    assert parse_notable_status("待确认（有阻塞项）") == "pending_blocking_review"

    monkeypatch.delenv("RECRUITER_HR_POLICY_ADMINS", raising=False)
    assert is_policy_admin_allowed("anyone") is True
    monkeypatch.setenv("RECRUITER_HR_POLICY_ADMINS", "staff-hr-1, dingtalk:staff-hr-2")
    assert is_policy_admin_allowed("staff-hr-1") is True
    assert is_policy_admin_allowed("staff-hr-2") is True
    assert is_policy_admin_allowed("other-user") is False

    view = build_policy_human_view({
        "criteria": [
            {"criterion_id": "C1", "name": "学历", "definition": "本科及以上", "level": "must"},
            {"criterion_id": "C2", "name": "英语", "definition": "CET-6优先", "level": "preferred"},
        ],
        "hard_filter_ids": ["C1"],
        "red_line_ids": [],
        "exclusions": [],
        "issues": [{"issue_id": "I1", "kind": "evaluation_hint", "severity": "warning", "message": "需面试核实"}],
    })
    assert "1. 学历：本科及以上" in view["hard_requirements_text"]
    assert "1. 英语：CET-6优先" in view["bonus_items_text"]
    assert "【提示】需面试核实" in view["issues_alert_text"]


def test_production_mode_auto_seeds_writable_workspace_policies(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("RECRUITER_POLICY_STORE_ROOT", raising=False)
    monkeypatch.delenv("RECRUITER_POLICY_REGISTRY_PATH", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("RECRUITER_REQUEST_DB", str(tmp_path / "workspace" / "hiring.sqlite3"))

    reg = PolicyRegistry()
    expected_dir = tmp_path / "workspace" / "policies"
    assert reg.registry_path == expected_dir / "registry.json"
    assert reg.store_root == expected_dir / "store"
    assert reg.registry_path.is_file()
    assert reg.store_root.is_dir()

    routes = reg.routes(include_inactive=True)
    assert len(routes) == 7
    assert reg.store.load_snapshot("POL-HRSSC-SPEC", version=1)["policy_id"] == "POL-HRSSC-SPEC"

    # Simulate HR editing a v1 route on production before a bundled v2 deploy arrives.
    old_routes = []
    for r in routes:
        if r.policy_id == "POL-HRSSC-SPEC":
            old_routes.append(PolicyRoute(
                policy_id=r.policy_id,
                version=1,
                profile_ids=r.profile_ids,
                titles=("HRSSC专员", "HR自定义别名"),
                retrieval_queries=r.retrieval_queries,
                default_location="上海",
                status="disabled",
                hr_note="HR手工备注",
                uploaded_by="hr-prod",
            ))
        else:
            old_routes.append(r)
    reg.save_routes(old_routes)

    # Re-initializing PolicyRegistry in production merges bundled newer versions
    # while strictly preserving HR-owned metadata.
    reg2 = PolicyRegistry()
    merged = reg2.find_route_by_policy_id("POL-HRSSC-SPEC")
    assert merged is not None
    assert merged.version == 2
    assert merged.status == "disabled"
    assert merged.titles == ("HRSSC专员", "HR自定义别名")
    assert merged.default_location == "上海"
    assert merged.hr_note == "HR手工备注"
    assert merged.uploaded_by == "hr-prod"


