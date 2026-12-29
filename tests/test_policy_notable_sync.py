"""Tests for PolicyNotableSyncEngine bidirectional sync and Agent tool wiring."""
from __future__ import annotations

import copy
import sys
import types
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
from rn.notable_sync import (
    POLICY_ATTACHMENT_COLUMN,
    POLICY_SHEET_COLUMNS,
    POLICY_SHEET_NAME,
    PolicyNotableSyncEngine,
)
from rn.policy_lifecycle import PolicyLifecycleService
from rn.resume_screening.decision.policy_registry import PolicyRegistry

_REAL_STORE = ROOT / "knowledge" / "recruiting" / "policies" / "store"


class _FakeNotableAttachmentClient:
    def __init__(self) -> None:
        self.sheets: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.records: dict[str, list[dict[str, Any]]] = {}
        self.uploads: list[str] = []
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def list_sheets(self) -> list[dict[str, Any]]:
        return list(self.sheets.values())

    def create_sheet(self, name: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
        sid = self._next_id("SH")
        doc = {"id": sid, "name": name}
        self.sheets[sid] = doc
        self.fields[sid] = [{"name": f["name"], "type": f.get("type", "text")} for f in fields]
        self.records[sid] = []
        return doc

    def list_fields(self, sheet_id: str) -> list[dict[str, Any]]:
        return list(self.fields.get(sheet_id) or [])

    def create_field(self, sheet_id: str, name: str, field_type: str = "text") -> dict[str, Any]:
        doc = {"name": name, "type": field_type}
        self.fields.setdefault(sheet_id, []).append(doc)
        return doc

    def list_all_records(self, sheet_id: str, *, max_results: int = 100) -> list[dict[str, Any]]:
        return [
            {"id": r["id"], "fields": dict(r["fields"])}
            for r in (self.records.get(sheet_id) or [])
        ]

    def create_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        for item in records:
            self.records[sheet_id].append({"id": self._next_id("REC"), "fields": dict(item["fields"])})
        return len(records)

    def update_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        by_id = {r["id"]: r for r in self.records.get(sheet_id) or []}
        for item in records:
            by_id[item["id"]]["fields"].update(item["fields"])
        return len(records)

    def upload_attachment(self, file_path: Path | str, file_name: str, mime_type: str | None = None) -> str:
        self.uploads.append(file_name)
        return f"TOK-{len(self.uploads)}"


def _load_real_template_bundle(policy_id: str = "POL-HRSSC-SPEC") -> dict[str, Any]:
    ver = parse_strict_json((_REAL_STORE / policy_id / "versions" / "0001.json").read_bytes())
    approval_id = ver["approval"]["approval_id"]
    return copy.deepcopy(
        parse_strict_json((_REAL_STORE / policy_id / "review_inputs" / f"{approval_id}.json").read_bytes())
    )


def _fake_builder(*, with_blocking: bool = False):
    template = _load_real_template_bundle("POL-HRSSC-SPEC")

    def _build(jd_text, *, role_id, role_name, policy_id, base_version=None, model=None, config=None):
        draft = copy.deepcopy(template["draft"])
        jd_ir = copy.deepcopy(template["jd_ir"])
        validation = copy.deepcopy(template["validation"])
        draft["policy_id"] = policy_id
        draft["role_id"] = role_id
        draft["role_name"] = role_name
        draft["base_version"] = base_version
        draft["draft_id"] = generate_opaque_id("DRF", [policy_id, base_version, role_name, utc_now_rfc3339()])
        if with_blocking:
            draft["issues"] = [*draft["issues"], {
                "issue_id": generate_opaque_id("ISS", ["blk", policy_id]),
                "kind": "ambiguous_requirement",
                "message": "待确认是否接受应届生。",
                "severity": "blocking",
                "source_refs": [],
                "related_ids": [],
            }]
        else:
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
            counts["guidance" if row.get("severity") == "warning" else "business"] += 1
        validation["issue_counts"] = counts
        return {"draft": draft, "jd_ir": jd_ir, "validation": validation}

    return _build


class _DummyModel:
    provider_id = "offline"
    model_id = "offline-test"
    model_version = "1.0"
    uses_network = False
    max_requests_per_generate = 1


def test_policy_notable_sync_push_idempotent_pull_and_promote(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _fake_builder(with_blocking=False))
    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    client = _FakeNotableAttachmentClient()
    lifecycle = PolicyLifecycleService(registry=reg, notable_pusher=lambda _ids: {"ok": True})
    engine = PolicyNotableSyncEngine(reg, client, lifecycle=lifecycle)

    # Create one auto-active policy.
    r1 = lifecycle.register_policy_from_jd(
        "岗位名称：财务专员\n1. 本科及以上学历。",
        position_title="财务专员",
        owner_staff_id="hr-001",
        model=_DummyModel(),
    )
    pid1 = r1["policy_id"]

    # Create one pending-blocking policy.
    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _fake_builder(with_blocking=True))
    r2 = lifecycle.register_policy_from_jd(
        "岗位名称：运维工程师\n负责集群维护。",
        position_title="运维工程师",
        owner_staff_id="hr-002",
        model=_DummyModel(),
    )
    pid2 = r2["policy_id"]

    # Initial sync creates 岗位Policy表 with simplified columns and uploads review.xlsx.
    first = engine.sync_once(direction="both")
    assert first["created"] == 2
    assert first["attachments"]["uploaded"] == 2
    sheet_id = next(s["id"] for s in client.list_sheets() if s["name"] == POLICY_SHEET_NAME)
    col_names = {f["name"] for f in client.list_fields(sheet_id)}
    assert set(POLICY_SHEET_COLUMNS).issubset(col_names)
    assert POLICY_ATTACHMENT_COLUMN in col_names

    # Second run is completely idempotent (0 updates, 0 duplicate uploads).
    second = engine.sync_once(direction="both")
    assert second["created"] == 0
    assert second["updated"] == 0
    assert second["unchanged"] == 2
    assert second["attachments"]["uploaded"] == 0
    assert second["attachments"]["skipped"] == 2

    # A disabled pending draft must still pass publication on reactivation.
    for record in client.records[sheet_id]:
        if record["fields"]["Policy ID"] == pid2:
            record["fields"]["审批状态"] = "已停用"
    engine.sync_once(direction="both")
    reg.reload()
    disabled = reg.find_route_by_policy_id(pid2, include_inactive=True)
    assert disabled.status == "disabled" and disabled.pending_draft_id and disabled.version is None

    # Simulate HR edits in Notable:
    # - pid1: disable + edit aliases/city/note
    # - pid2: approve blocking draft ("已复核")
    for rec in client.records[sheet_id]:
        if rec["fields"]["Policy ID"] == pid1:
            rec["fields"]["审批状态"] = "已停用"
            rec["fields"]["匹配别名"] = "财务专员、会计专员"
            rec["fields"]["默认城市"] = "上海"
            rec["fields"]["HR备注"] = "本季度暂缓"
        elif rec["fields"]["Policy ID"] == pid2:
            rec["fields"]["审批状态"] = "已复核"
            rec["fields"]["HR备注"] = "确认接受优秀应届生"

    third = engine.sync_once(direction="both")
    assert third["pulled_updates"] >= 2
    assert pid2 in third["promoted_from_notable"]

    reg.reload()
    route1 = reg.find_route_by_policy_id(pid1)
    assert route1 is not None
    assert route1.status == "disabled"
    assert route1.default_location == "上海"
    assert route1.hr_note == "本季度暂缓"
    assert list(route1.titles) == ["财务专员", "会计专员"]
    assert reg.find_route({"position_title": "财务专员"}) is None

    route2 = reg.find_route_by_policy_id(pid2)
    assert route2 is not None
    assert route2.status == "active"
    assert route2.version == 1
    assert route2.pending_draft_id == ""
    assert reg.resolve({"position_title": "运维工程师"}) is not None
    # Promotion uploaded the newly frozen v1 review.xlsx attachment.
    assert third["attachments"]["uploaded"] == 1

    # Verify HR-editable columns on pid1 were NOT clobbered.
    rec1 = next(r for r in client.records[sheet_id] if r["fields"]["Policy ID"] == pid1)
    assert rec1["fields"]["审批状态"] == "已停用"
    assert rec1["fields"]["匹配别名"] == "财务专员、会计专员"


def test_agent_toolkit_policy_tools_wiring(tmp_path: Path, monkeypatch):
    # Allow importing rn.agent.tools on environments without pymysql.
    if "pymysql" not in sys.modules:
        fake_pymysql = types.ModuleType("pymysql")
        fake_pymysql.cursors = types.SimpleNamespace(DictCursor=object)
        monkeypatch.setitem(sys.modules, "pymysql", fake_pymysql)

    monkeypatch.setattr("rn.policy_lifecycle.build_policy_v2_draft", _fake_builder(with_blocking=False))
    from rn.agent.tools import RecruiterToolKit
    from rn.hiring_requests import HiringRequestRepository

    reg = PolicyRegistry(store_root=tmp_path / "store", registry_path=tmp_path / "registry.json")
    lifecycle = PolicyLifecycleService(registry=reg, notable_pusher=lambda _ids: {"ok": True})
    req_repo = HiringRequestRepository(tmp_path / "requests.sqlite3")
    toolkit = RecruiterToolKit(
        request_repo=req_repo,
        policy_registry=reg,
        screening_service=object(),
        policy_builder_model=_DummyModel(),
        policy_lifecycle=lifecycle,
    )

    se: dict[str, Any] = {}
    out = toolkit.execute(
        "register_policy_from_jd",
        {"jd_text": "岗位名称：法务专员\n本科及以上学历。", "position_title": "法务专员"},
        owner="hr-001",
        conversation_id="c1",
        side_effects=se,
    )
    assert out["status"] == "PUBLISHED"
    pid = out["policy_id"]

    listed = toolkit.execute("manage_registered_policy", {"action": "list"}, owner="hr-001", conversation_id="c1", side_effects=se)
    assert listed["count"] == 1
    assert listed["policies"][0]["policy_id"] == pid

    disabled = toolkit.execute(
        "manage_registered_policy",
        {"action": "disable", "position_title": "法务专员"},
        owner="hr-001",
        conversation_id="c1",
        side_effects=se,
    )
    assert disabled["route_status"] == "disabled"
    assert reg.find_route({"position_title": "法务专员"}) is None
