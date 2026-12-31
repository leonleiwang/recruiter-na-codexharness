from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime"))

from rn.notable_sync import (
    SHEET_ORDER,
    SHEET_SCHEMAS,
    McpNotableClient,
    NotableApiError,
    NotableClient,
    NotableSyncEngine,
    project_tables,
    resolve_union_id,
)
from rn.notable_sync import __main__ as notable_main
from rn.notable_sync import client as notable_client_mod
from rn.notable_sync import mcp_client as notable_mcp_mod
from rn.resume_screening.decision.policy_registry import PolicyRegistry


class FakeNotableClient:
    def __init__(self) -> None:
        self.sheets: dict[str, dict[str, Any]] = {}
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.records: dict[str, list[dict[str, Any]]] = {}
        self.created_fields: list[tuple[str, str]] = []
        self.create_calls: list[int] = []
        self.update_calls: list[int] = []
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
        self.created_fields.append((sheet_id, name))
        return doc

    def list_all_records(self, sheet_id: str, *, max_results: int = 100) -> list[dict[str, Any]]:
        return [
            {"id": r["id"], "fields": dict(r["fields"])}
            for r in (self.records.get(sheet_id) or [])
        ]

    def create_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(records), step):
            chunk = records[idx: idx + step]
            self.create_calls.append(len(chunk))
            for item in chunk:
                self.records[sheet_id].append({"id": self._next_id("REC"), "fields": dict(item["fields"])})
        return len(records)

    def update_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        step = max(1, min(100, int(batch_size)))
        by_id = {r["id"]: r for r in self.records.get(sheet_id) or []}
        for idx in range(0, len(records), step):
            chunk = records[idx: idx + step]
            self.update_calls.append(len(chunk))
            for item in chunk:
                by_id[item["id"]]["fields"].update(item["fields"])
        return len(records)


class FakeReader:
    def __init__(self, tables: dict[str, list[dict[str, str]]]) -> None:
        self._tables = tables

    def read_all(self) -> dict[str, list[dict[str, str]]]:
        return self._tables


def _sample_tables() -> dict[str, list[dict[str, str]]]:
    return project_tables(
        positions=[
            {"id": 1, "position_name": "HRSSC专员", "aliases": '["HRSSC"]', "status": "ACTIVE", "updated_at": "2026-12-23 10:00:00.123456"},
            {"id": 2, "position_name": "行政前台", "aliases": "[]", "status": "ACTIVE", "updated_at": "2026-12-23 09:00:00"},
        ],
        candidates=[
            {"id": 101, "name": "吴晓林", "phone": "13800138001", "email": "wx@example.com", "identity_status": "NORMAL", "first_seen_at": "2026-12-01 08:00:00", "last_seen_at": "2026-12-20 08:00:00"},
            {"id": 105, "name": None, "phone": "13800138005", "email": "", "identity_status": "UNVERIFIED", "first_seen_at": "2026-12-02 08:00:00", "last_seen_at": "2026-12-21 08:00:00"},
        ],
        resumes=[
            {
                "id": 201,
                "candidate_id": 101,
                "name": "吴晓林",
                "phone": "13800138001",
                "email": "wx@example.com",
                "quality_status": "VALID",
                "degree": "本科",
                "college": "浙江大学",
                "major": "人力资源管理",
                "grad_time": "2020",
                "work_year": "6.0",
                "work_company": "某公司",
                "work_position": "HRSSC专员",
                "current_city": "杭州",
                "expected_city": "杭州",
                "expected_salary": "12k",
                "skills_objs": json.dumps([{"skill_name": "社保公积金"}, {"skill_name": "SAP"}]),
                "job_exp_objs": json.dumps([{"start": "2021.01", "end": "至今", "company": "某公司", "position": "HRSSC", "description": "负责多地社保公积金增减员与员工服务" * 15}]),
                "proj_exp_objs": json.dumps([{"name": "共享中心上线", "role": "核心成员", "description": "梳理SOP" * 30}]),
                "resume_parse_time": "2026-12-20 09:00:00",
            },
            {
                "id": 205,
                "candidate_id": 105,
                "name": "",
                "phone": "13800138005",
                "email": "",
                "quality_status": "VALID",
                "degree": "本科",
                "college": "",
                "major": "",
                "grad_time": "",
                "work_year": "2.0",
                "work_company": "",
                "work_position": "SSC专员",
                "current_city": "杭州",
                "expected_city": "",
                "expected_salary": "",
                "skills_objs": "[]",
                "job_exp_objs": "[]",
                "proj_exp_objs": "[]",
                "resume_parse_time": "2026-12-21 09:00:00",
            },
        ],
        applications=[
            {"id": 301, "position_id": 1, "candidate_id": 101, "resume_id": 201, "submitted_at": "2026-12-20 08:00:00"},
            {"id": 305, "position_id": 1, "candidate_id": 105, "resume_id": 205, "submitted_at": "2026-12-21 08:00:00"},
        ],
        policy_registry=PolicyRegistry(),
    )


def test_project_tables_anonymous_name_hr_columns_and_bounded_summary():
    tables = _sample_tables()
    assert tuple(tables.keys()) == SHEET_ORDER
    assert len(SHEET_SCHEMAS["岗位表"]) == 6
    assert len(SHEET_SCHEMAS["候选人表"]) == 11
    assert len(SHEET_SCHEMAS["简历表"]) == 18

    pos_by_id = {r["岗位ID"]: r for r in tables["岗位表"]}
    assert set(pos_by_id["1"].keys()) == set(SHEET_SCHEMAS["岗位表"])
    assert pos_by_id["1"]["有效投递人数"] == "2"
    assert pos_by_id["1"]["Policy状态"] == "自动生效-待抽检(POL-HRSSC-SPEC v5)"
    assert pos_by_id["2"]["Policy状态"] == "未配置"
    assert "别名" not in pos_by_id["1"]
    assert "是否已配置Policy" not in pos_by_id["1"]
    assert "更新时间" not in pos_by_id["1"]

    cand_by_id = {r["候选人ID"]: r for r in tables["候选人表"]}
    assert set(cand_by_id["101"].keys()) == set(SHEET_SCHEMAS["候选人表"])
    assert cand_by_id["105"]["姓名"] == "匿名候选人（#105）"
    assert cand_by_id["101"]["手机号"] == "13800138001"
    assert cand_by_id["101"]["投递岗位汇总"] == "HRSSC专员"
    assert "身份状态" not in cand_by_id["101"]
    assert "首次入库时间" not in cand_by_id["101"]

    res_by_id = {r["简历ID"]: r for r in tables["简历表"]}
    assert set(res_by_id["201"].keys()) == set(SHEET_SCHEMAS["简历表"])
    assert res_by_id["205"]["姓名"] == "匿名候选人（#105）"
    assert res_by_id["201"]["技能标签"] == "社保公积金、SAP"
    assert len(res_by_id["201"]["工作/项目精简摘要"]) <= 400
    assert "邮箱" not in res_by_id["201"]
    assert "解析质量" not in res_by_id["201"]
    assert "解析时间" not in res_by_id["201"]


def test_sync_bootstrap_idempotent_and_overwrites_manual_edits():
    client = FakeNotableClient()
    engine = NotableSyncEngine(FakeReader(_sample_tables()), client)

    first = engine.sync_once(dry_run=False)
    assert first["sheets"]["岗位表"] == {"source": 2, "created": 2, "updated": 0, "unchanged": 0}
    assert first["sheets"]["候选人表"] == {"source": 2, "created": 2, "updated": 0, "unchanged": 0}
    assert first["sheets"]["简历表"] == {"source": 2, "created": 2, "updated": 0, "unchanged": 0}

    second = engine.sync_once(dry_run=False)
    assert second["sheets"]["候选人表"] == {"source": 2, "created": 0, "updated": 0, "unchanged": 2}

    # Simulate manual edit inside DingTalk Notable -> next sync overwrites it back to MySQL
    cand_sid = next(sid for sid, s in client.sheets.items() if s["name"] == "候选人表")
    client.records[cand_sid][0]["fields"]["姓名"] = "被误改的名字"
    third = engine.sync_once(dry_run=False)
    assert third["sheets"]["候选人表"] == {"source": 2, "created": 0, "updated": 1, "unchanged": 1}
    assert client.records[cand_sid][0]["fields"]["姓名"] == "吴晓林"


def test_sync_creates_missing_column_and_dry_run_skips_api():
    client = FakeNotableClient()
    # Pre-create 岗位表 missing 2 columns
    sid = client.create_sheet("岗位表", [{"name": c, "type": "text"} for c in SHEET_SCHEMAS["岗位表"][:-2]])["id"]
    engine = NotableSyncEngine(FakeReader(_sample_tables()), client)

    dry = engine.sync_once(dry_run=True)
    assert dry["dry_run"] is True
    assert "13800138001" not in json.dumps(dry, ensure_ascii=False)
    assert client.created_fields == []

    engine.sync_once(dry_run=False)
    added = [name for s, name in client.created_fields if s == sid]
    assert added == list(SHEET_SCHEMAS["岗位表"][-2:])


def test_sync_batches_over_100_records():
    client = FakeNotableClient()
    many_positions = [
        {"岗位ID": str(i), "岗位名称": f"岗位{i}", "状态": "ACTIVE", "有效投递人数": "0", "最近投递时间": ""}
        for i in range(1, 136)
    ]
    tables = {"岗位表": many_positions, "候选人表": [], "简历表": []}
    engine = NotableSyncEngine(FakeReader(tables), client)
    res = engine.sync_once(dry_run=False)
    assert res["sheets"]["岗位表"]["created"] == 135
    assert client.create_calls == [100, 35]


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeTokenProvider:
    def get_token(self) -> str:
        return "fake-access-token"


def test_resolve_union_id_success(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_post(url: str, *, params: dict[str, Any], json: dict[str, Any], timeout: float, allow_redirects: bool):
        captured["url"] = url
        captured["params"] = params
        captured["json"] = json
        captured["timeout"] = timeout
        captured["allow_redirects"] = allow_redirects
        return _FakeResponse(200, {"errcode": 0, "result": {"unionid": "uid-abc-123"}})

    monkeypatch.setattr(notable_client_mod.requests, "post", fake_post)
    uid = resolve_union_id("staff01", _FakeTokenProvider())  # type: ignore[arg-type]
    assert uid == "uid-abc-123"
    assert captured["url"] == "https://oapi.dingtalk.com/topapi/v2/user/get"
    assert captured["params"] == {"access_token": "fake-access-token"}
    assert captured["json"] == {"userid": "staff01"}
    assert captured["allow_redirects"] is False


def test_resolve_union_id_error_surfaces_safe_code_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: Any):
        return _FakeResponse(
            200,
            {
                "errcode": 60011,
                "sub_code": "ACCESS_DENIED",
                "errmsg": "secret-token-should-not-leak",
            },
        )

    monkeypatch.setattr(notable_client_mod.requests, "post", fake_post)
    with pytest.raises(NotableApiError) as exc_info:
        resolve_union_id("staff01", _FakeTokenProvider())  # type: ignore[arg-type]
    msg = str(exc_info.value)
    assert msg == "DINGTALK_USER_GET_ERRCODE_60011:ACCESS_DENIED"
    assert "secret-token-should-not-leak" not in msg


def test_build_client_prefers_operator_id_and_falls_back_to_staff_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DINGTALK_CLIENT_ID", "cid")
    monkeypatch.setenv("DINGTALK_CLIENT_SECRET", "csec")
    monkeypatch.setenv("DINGTALK_NOTABLE_BASE_ID", "base-1")
    monkeypatch.setenv("DINGTALK_NOTABLE_OPERATOR_ID", "explicit-uid")
    monkeypatch.setenv("DINGTALK_NOTABLE_OPERATOR_STAFF_ID", "staff-1")

    called: list[str] = []

    def fake_resolve(staff_id: str, tokens: Any) -> str:
        called.append(staff_id)
        return "resolved-uid"

    monkeypatch.setattr(notable_main, "resolve_union_id", fake_resolve)
    c1 = notable_main._build_client()
    assert c1.operator_id == "explicit-uid"
    assert called == []

    monkeypatch.delenv("DINGTALK_NOTABLE_OPERATOR_ID", raising=False)
    c2 = notable_main._build_client()
    assert c2.operator_id == "resolved-uid"
    assert called == ["staff-1"]


def test_notable_client_surfaces_safe_error_code_on_403(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_request(method: str, url: str, **kwargs: Any):
        return _FakeResponse(403, {"code": "Forbidden.AccessDenied", "message": "sensitive detail"})

    monkeypatch.setattr(notable_client_mod.requests, "request", fake_request)
    client = NotableClient("base-1", "uid-1", _FakeTokenProvider())  # type: ignore[arg-type]
    with pytest.raises(NotableApiError) as exc_info:
        client.list_sheets()
    assert str(exc_info.value) == "NOTABLE_HTTP_403:Forbidden.AccessDenied"
    assert "sensitive detail" not in str(exc_info.value)


class _FakeMcpResponse:
    def __init__(self, status_code: int, payload: dict[str, Any], content_type: str = "application/json") -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = {"content-type": content_type}
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_mcp_create_sheet_splits_over_15_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float, allow_redirects: bool):
        tool = json["params"]["name"]
        args = json["params"]["arguments"]
        calls.append((tool, args))
        if tool == "create_table":
            return _FakeMcpResponse(200, {"jsonrpc": "2.0", "id": json["id"], "result": {"structuredContent": {"success": True, "data": {"tableId": "TBL_NEW"}}}})
        return _FakeMcpResponse(200, {"jsonrpc": "2.0", "id": json["id"], "result": {"structuredContent": {"success": True, "data": {}}}})

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_post)
    client = McpNotableClient("base-1", "https://mcp-gw.dingtalk.com/server/abc?key=secret-key")
    cols = [{"name": c, "type": "text"} for c in SHEET_SCHEMAS["简历表"]]
    assert len(cols) == 18
    created = client.create_sheet("简历表", cols)
    assert created == {"id": "TBL_NEW", "name": "简历表"}
    assert [c[0] for c in calls] == ["create_table", "create_fields"]
    assert len(calls[0][1]["fields"]) == 15
    assert len(calls[1][1]["fields"]) == 3
    assert calls[1][1]["tableId"] == "TBL_NEW"


def test_mcp_records_pagination_and_field_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float, allow_redirects: bool):
        tool = json["params"]["name"]
        args = json["params"]["arguments"]
        calls.append((tool, args))
        if tool == "get_fields":
            data = {"fields": [{"fieldId": "f1", "fieldName": "岗位ID", "type": "text"}, {"fieldId": "f2", "fieldName": "岗位名称", "type": "text"}]}
        elif tool == "query_records":
            if "cursor" not in args:
                data = {"records": [{"recordId": "r1", "cells": {"f1": "1", "f2": "HR"}}], "nextCursor": "cur-2"}
            else:
                data = {"records": [{"recordId": "r2", "cells": {"f1": "2", "f2": "行政"}}], "nextCursor": ""}
        else:
            data = {}
        return _FakeMcpResponse(200, {"jsonrpc": "2.0", "id": json["id"], "result": {"structuredContent": {"success": True, "data": data}}})

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_post)
    client = McpNotableClient("base-1", "https://mcp-gw.dingtalk.com/server/abc?key=secret-key")
    rows = client.list_all_records("tbl-1")
    assert rows == [
        {"id": "r1", "fields": {"岗位ID": "1", "岗位名称": "HR"}},
        {"id": "r2", "fields": {"岗位ID": "2", "岗位名称": "行政"}},
    ]

    many = [{"fields": {"岗位ID": str(i), "岗位名称": f"P{i}"}} for i in range(1, 105)]
    assert client.create_records("tbl-1", many) == 104
    create_calls = [a for t, a in calls if t == "create_records"]
    assert [len(c["records"]) for c in create_calls] == [100, 4]
    assert create_calls[0]["records"][0] == {"cells": {"f1": "1", "f2": "P1"}}

    assert client.update_records("tbl-1", [{"id": "r1", "fields": {"岗位ID": "1", "岗位名称": "HRBP"}}]) == 1
    upd_call = [a for t, a in calls if t == "update_records"][0]
    assert upd_call["records"] == [{"recordId": "r1", "cells": {"f1": "1", "f2": "HRBP"}}]


def test_mcp_tool_error_never_leaks_key(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: Any):
        return _FakeMcpResponse(
            200,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "success": False,
                        "code": "NO_PERMISSION",
                        "message": "denied",
                    },
                },
            },
        )

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_post)
    client = McpNotableClient("base-1", "https://mcp-gw.dingtalk.com/server/abc?key=super-secret-key")
    with pytest.raises(NotableApiError) as exc_info:
        client.list_sheets()
    msg = str(exc_info.value)
    assert msg == "NOTABLE_MCP_TOOL_ERROR:get_base:NO_PERMISSION"
    assert "super-secret-key" not in msg


def test_build_client_prefers_mcp_without_dingtalk_app_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DINGTALK_CLIENT_ID", raising=False)
    monkeypatch.delenv("DINGTALK_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("DINGTALK_NOTABLE_OPERATOR_ID", raising=False)
    monkeypatch.delenv("DINGTALK_NOTABLE_OPERATOR_STAFF_ID", raising=False)
    monkeypatch.setenv("DINGTALK_NOTABLE_BASE_ID", "base-mcp")
    monkeypatch.setenv("DINGTALK_NOTABLE_MCP_URL", "https://mcp-gw.dingtalk.com/server/abc?key=k")
    client = notable_main._build_client()
    assert isinstance(client, McpNotableClient)
    assert client.base_id == "base-mcp"


def test_mcp_rejects_v2_status_error_and_batch_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_status_err(url: str, **kwargs: Any):
        return _FakeMcpResponse(
            200,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "status": "error",
                        "error": {"code": "RATE_LIMITED"},
                        "data": {},
                    },
                },
            },
        )

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_status_err)
    client = McpNotableClient("base-1", "https://mcp-gw.dingtalk.com/server/abc?key=secret-k")
    with pytest.raises(NotableApiError) as exc_info:
        client.list_sheets()
    assert str(exc_info.value) == "NOTABLE_MCP_TOOL_ERROR:get_base:RATE_LIMITED"
    assert "secret-k" not in str(exc_info.value)

    def fake_partial_fields(url: str, **kwargs: Any):
        return _FakeMcpResponse(
            200,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "status": "success",
                        "error": {},
                        "data": {"failedCount": 1, "batchStatus": "partial"},
                    },
                },
            },
        )

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_partial_fields)
    with pytest.raises(NotableApiError) as exc_info2:
        client.create_field("tbl-1", "技能标签")
    assert str(exc_info2.value) == "NOTABLE_MCP_BATCH_FAILED:create_fields:failed=1:partial"

    def fake_create_mismatch(url: str, **kwargs: Any):
        tool = kwargs["json"]["params"]["name"]
        if tool == "get_fields":
            data = {"fields": [{"fieldId": "f1", "fieldName": "岗位ID", "type": "text"}]}
        else:
            data = {"newRecordIds": ["only-one"]}
        return _FakeMcpResponse(
            200,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {"status": "success", "error": {}, "data": data},
                },
            },
        )

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_create_mismatch)
    with pytest.raises(NotableApiError) as exc_info3:
        client.create_records("tbl-1", [{"fields": {"岗位ID": "1"}}, {"fields": {"岗位ID": "2"}}])
    assert str(exc_info3.value) == "NOTABLE_MCP_CREATE_COUNT_MISMATCH:expected=2:actual=1"


def test_mcp_upload_attachment_success_and_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"%PDF-1.4\nhello")
    seen: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any):
        seen["prep_args"] = kwargs["json"]["params"]["arguments"]
        return _FakeMcpResponse(
            200,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "isError": False,
                    "structuredContent": {
                        "status": "success",
                        "error": {},
                        "data": {
                            "uploadUrl": "https://oss.example.com/signed?sig=secret-sig",
                            "uploadHeaders": {"Content-Type": "application/pdf"},
                            "fileToken": "ft_abc123",
                        },
                    },
                },
            },
        )

    def fake_put(url: str, *, headers: dict[str, str], data: bytes, timeout: float, allow_redirects: bool):
        seen["put_url"] = url
        seen["put_headers"] = headers
        seen["put_data"] = data
        seen["put_redirects"] = allow_redirects
        return _FakeMcpResponse(200, {})

    monkeypatch.setattr(notable_mcp_mod.requests, "post", fake_post)
    monkeypatch.setattr(notable_mcp_mod.requests, "put", fake_put)
    client = McpNotableClient("base-1", "https://mcp-gw.dingtalk.com/server/abc?key=secret-k")
    token = client.upload_attachment(pdf, "吴晓林-简历.pdf", "application/pdf")
    assert token == "ft_abc123"
    assert seen["prep_args"] == {"baseId": "base-1", "fileName": "吴晓林-简历.pdf", "size": len(b"%PDF-1.4\nhello"), "mimeType": "application/pdf"}
    assert seen["put_headers"] == {"Content-Type": "application/pdf"}
    assert seen["put_data"] == b"%PDF-1.4\nhello"
    assert seen["put_redirects"] is False

    def fake_put_fail(url: str, **kwargs: Any):
        return _FakeMcpResponse(403, {})

    monkeypatch.setattr(notable_mcp_mod.requests, "put", fake_put_fail)
    with pytest.raises(NotableApiError) as exc_info:
        client.upload_attachment(pdf, "吴晓林-简历.pdf")
    assert str(exc_info.value) == "NOTABLE_ATTACHMENT_PUT_HTTP_403"
    assert "secret-sig" not in str(exc_info.value)


class _AttachmentFakeClient(FakeNotableClient):
    def __init__(self) -> None:
        super().__init__()
        self.uploaded_files: list[str] = []

    def upload_attachment(self, file_path: Path, file_name: str, mime_type: str | None = None) -> str:
        self.uploaded_files.append(file_name)
        return f"ft_{len(self.uploaded_files)}"


class _AttachmentFakeReader(FakeReader):
    def __init__(self, tables: dict[str, list[dict[str, str]]], att_map: dict[str, dict[str, Any]]) -> None:
        super().__init__(tables)
        self._att_map = att_map

    def read_resume_attachments(self) -> dict[str, dict[str, Any]]:
        return self._att_map


def test_sync_engine_uploads_attachments_incrementally(tmp_path: Path) -> None:
    pdf1 = tmp_path / "r1.pdf"
    pdf2 = tmp_path / "r2.pdf"
    pdf1.write_bytes(b"%PDF-1.4\n1")
    pdf2.write_bytes(b"%PDF-1.4\n2")

    client = _AttachmentFakeClient()
    reader = _AttachmentFakeReader(
        _sample_tables(),
        {
            "201": {"file_path": pdf1, "file_name": "a.pdf", "mime_type": "application/pdf"},
            "205": {"file_path": pdf2, "file_name": "b.pdf", "mime_type": "application/pdf"},
        },
    )
    engine = NotableSyncEngine(reader, client)

    first = engine.sync_once(dry_run=False)
    assert first["sheets"]["简历表"]["attachments"] == {"eligible": 2, "uploaded": 2, "skipped": 0, "failed": 0}
    assert client.uploaded_files == ["a.pdf", "b.pdf"]
    res_sid = next(sid for sid, s in client.sheets.items() if s["name"] == "简历表")
    assert any(f["name"] == "简历原件" and f["type"] == "attachment" for f in client.fields[res_sid])

    second = engine.sync_once(dry_run=False)
    assert second["sheets"]["简历表"]["attachments"] == {"eligible": 2, "uploaded": 0, "skipped": 2, "failed": 0}
    assert client.uploaded_files == ["a.pdf", "b.pdf"]

    pdf1.write_bytes(b"%PDF-1.4\nnew original")
    third = engine.sync_once(dry_run=False)
    assert third["sheets"]["简历表"]["attachments"]["uploaded"] == 1
    assert client.uploaded_files == ["a.pdf", "b.pdf", "a.pdf"]

    pdf2.write_bytes(b"%PDF-1.4\nchanged")
    upload = client.upload_attachment
    def unavailable(*args):
        raise RuntimeError("UPLOAD_UNAVAILABLE")

    client.upload_attachment = unavailable
    with pytest.raises(RuntimeError, match="RESUME_ATTACHMENT_SYNC_FAILED:1"):
        engine.sync_once(dry_run=False)
    client.upload_attachment = upload
    retry = engine.sync_once(dry_run=False)
    assert retry["sheets"]["简历表"]["attachments"]["uploaded"] == 1
    assert client.uploaded_files[-1] == "b.pdf"


def test_notable_resume_link_resolver_lookup_cache_and_tie_break() -> None:
    from rn.notable_sync.record_links import (
        NotableResumeLinkResolver,
        build_notable_record_url,
        extract_intake_candidate_id,
    )

    assert build_notable_record_url("base123", "sheet456", "row789") == (
        "https://alidocs.dingtalk.com/notable/record?dentryUuid=base123&rowId=row789&sheetId=sheet456&ddtab=true#row=row789"
    )
    assert build_notable_record_url("base123", "sheet456", "row789", "view001") == (
        "https://alidocs.dingtalk.com/notable/record?dentryUuid=base123&rowId=row789&sheetId=sheet456&viewId=view001&ddtab=true#row=row789"
    )
    assert extract_intake_candidate_id("INTAKE-recruiterdev-103") == "103"
    assert extract_intake_candidate_id("42") == "42"
    assert extract_intake_candidate_id("CAND-LEGACY") == ""

    calls = {"list": 0}

    class _FakeLinkClient:
        def list_sheets(self):
            return [{"id": "S_JOB", "name": "岗位表"}, {"id": "S_RES", "name": "简历表"}]

        def list_all_records(self, sheet_id: str):
            calls["list"] += 1
            assert sheet_id == "S_RES"
            return [
                {"id": "R_OLD", "fields": {"简历ID": "201", "候选人ID": "103"}},
                {"id": "R_NEW", "fields": {"简历ID": "205", "候选人ID": "103"}},
                {"id": "R_OTHER", "fields": {"简历ID": "300", "候选人ID": "88"}},
            ]

    resolver = NotableResumeLinkResolver(
        "base123",
        view_id="view001",
        client_factory=lambda: _FakeLinkClient(),
        ttl_seconds=300.0,
        refresh_cooldown_seconds=300.0,
    )
    # Exact resume_id lookup
    assert resolver.url_for({"candidate_id": "INTAKE-recruiterdev-103", "resume_id": "201"}) == (
        "https://alidocs.dingtalk.com/notable/record?dentryUuid=base123&rowId=R_OLD&sheetId=S_RES&viewId=view001&ddtab=true#row=R_OLD"
    )
    # Candidate fallback chooses latest numeric 简历ID (205 -> R_NEW) and hits cache
    assert resolver.url_for({"candidate_id": "INTAKE-recruiterdev-103"}) == (
        "https://alidocs.dingtalk.com/notable/record?dentryUuid=base123&rowId=R_NEW&sheetId=S_RES&viewId=view001&ddtab=true#row=R_NEW"
    )
    assert resolver.url_for({"candidate_id": "MISSING"}) is None
    assert calls["list"] == 1


def test_notable_resume_link_resolver_handles_errors_gracefully() -> None:
    from rn.notable_sync.record_links import NotableResumeLinkResolver

    def _boom():
        raise RuntimeError("network down")

    resolver = NotableResumeLinkResolver(
        "base123",
        client_factory=_boom,
        ttl_seconds=300.0,
        refresh_cooldown_seconds=300.0,
    )
    assert resolver.url_for({"candidate_id": "INTAKE-recruiterdev-103"}) is None


def test_screening_notable_writer_creates_sheet_and_writes_all_candidates() -> None:
    from rn.notable_sync.screening_sync import (
        RESUME_LINK_COLUMN,
        SCREENING_RESULT_PREFIX_COLUMNS,
        SCREENING_RESULT_SHEET_NAME,
        SCREENING_RESULT_SUFFIX_COLUMNS,
        ScreeningNotableWriter,
    )

    state: dict[str, Any] = {"sheets": [], "fields": {}, "records": []}

    class _FakeNotableClient:
        def list_sheets(self):
            return list(state["sheets"])

        def create_sheet(self, name, fields):
            sheet = {"id": "S_SCR", "name": name}
            state["sheets"].append(sheet)
            state["fields"]["S_SCR"] = list(fields)
            return sheet

        def list_fields(self, sheet_id):
            return list(state["fields"].get(sheet_id, []))

        def create_field(self, sheet_id, name, field_type="text"):
            state["fields"].setdefault(sheet_id, []).append({"name": name, "type": field_type})

        def create_records(self, sheet_id, records, *, batch_size=100):
            assert sheet_id == "S_SCR"
            for item in records:
                assert isinstance(item, dict) and isinstance(item.get("fields"), dict)
                state["records"].append(item["fields"])
            return len(records)

    class _FakeLinks:
        enabled = True

        def url_for(self, candidate):
            return f"https://alidocs.dingtalk.com/notable/record?rowId=ROW_{candidate.get('resume_id')}"

    writer = ScreeningNotableWriter("base123", client_factory=lambda: _FakeNotableClient())
    req = {"request_id": "REQ-1", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"}
    result = {
        "recommendations": [
            {
                "recommendation_order": 1,
                "candidate_id": "INTAKE-1",
                "resume_id": "101",
                "name": "甲",
                "readiness": "ready",
                "matched_tag_count": 2,
                "applicable_tag_count": 3,
                "tag_statuses": [
                    {"name": "社保公积金", "status": "matched", "evidence": "负责五省社保缴纳", "reason": ""},
                    {"name": "SOP梳理", "status": "partial", "evidence": "参与过制度修订", "reason": ""},
                    {"name": "人力分析", "status": "unknown", "evidence": "", "reason": "未提及"},
                ],
                "hard_check_summary": {
                    "items": [{"name": "本科及以上", "status": "pass", "evidence": "样例大学 本科"}]
                },
                "interview_focus": [{"item": "人力分析", "question_direction": "核实报表经验"}],
                "summary": {"education": "本科", "school": "样例大学", "work_years": "3年"},
            },
            {
                "recommendation_order": 2,
                "candidate_id": "INTAKE-2",
                "resume_id": "102",
                "name": "乙",
                "readiness": "needs_verification",
                "matched_tag_count": 1,
                "applicable_tag_count": 3,
                "tag_statuses": [{"name": "社保公积金", "status": "matched", "evidence": "处理杭州社保"}],
                "hard_check_summary": {
                    "items": [{"name": "本科及以上", "status": "unknown", "reason": "学历未写明"}]
                },
                "needs_verification": [{"item": "SSC交付", "reason": "需确认全流程经验"}],
                "summary": {"education": "大专"},
            },
        ],
        "rejected_candidates": [
            {
                "candidate_id": "INTAKE-3",
                "resume_id": "103",
                "name": "丙",
                "decision": "fail",
                "hard_check_summary": {
                    "items": [{"name": "本科及以上", "status": "fail", "evidence": "中专学历"}]
                },
                "fail_reasons": [{"criterion": "本科及以上", "reason": "学历为中专"}],
                "tag_statuses": [{"name": "社保公积金", "status": "not_satisfied", "evidence": "无相关经验"}],
                "matched_tag_count": 0,
                "applicable_tag_count": 3,
                "summary": {"education": "中专"},
            }
        ],
    }

    report = writer.write_screening_result(req, result, notable_links=_FakeLinks())
    assert report == {"written": 3, "deleted": 0, "sheet_name": "筛选结果-HRSSC专员", "sheet_id": "S_SCR"}
    expected_cols = [
        *SCREENING_RESULT_PREFIX_COLUMNS,
        "社保公积金",
        "SOP梳理",
        "人力分析",
        *[c for c, _ in SCREENING_RESULT_SUFFIX_COLUMNS],
    ]
    assert [f["name"] for f in state["fields"]["S_SCR"]] == expected_cols
    link_field = next(f for f in state["fields"]["S_SCR"] if f["name"] == RESUME_LINK_COLUMN)
    assert link_field["type"] == "url"
    assert [r["推荐顺序"] for r in state["records"]] == ["1", "2", "未通过-1"]
    assert [r["推荐结论"] for r in state["records"]] == ["✅ 直接推荐", "⚠️ 待核实推荐", "❌ 硬门槛未通过"]
    assert "本科及以上 ✅" in state["records"][0]["硬门槛情况"]
    assert "样例大学 本科" in state["records"][0]["硬门槛简历引文"]
    assert "本科及以上 ⚠️（待核实）" in state["records"][1]["硬门槛情况"]
    assert "本科及以上 ❌" in state["records"][2]["硬门槛情况"]
    assert "负责五省社保缴纳" in state["records"][0]["社保公积金"]
    assert "⚠️ 部分匹配" in state["records"][0]["SOP梳理"]
    assert "❓ 简历未提及" in state["records"][0]["人力分析"]
    assert state["records"][0][RESUME_LINK_COLUMN] == {
        "link": "https://alidocs.dingtalk.com/notable/record?rowId=ROW_101",
        "text": "查看简历",
    }
    assert "学历为中专" in state["records"][2]["未通过原因"]
    assert "❌ 不满足" in state["records"][2]["社保公积金"]


def test_screening_notable_writer_url_string_retry_fallback() -> None:
    from rn.notable_sync.client import NotableApiError
    from rn.notable_sync.screening_sync import RESUME_LINK_COLUMN, ScreeningNotableWriter

    saved: list[dict[str, Any]] = []
    attempts = {"count": 0}

    class _StrictUrlStringClient:
        def list_sheets(self):
            return [{"id": "S_SCR", "name": "筛选结果-HRSSC专员"}]

        def list_fields(self, sheet_id):
            return [{"name": RESUME_LINK_COLUMN, "type": "url"}]

        def create_field(self, sheet_id, name, field_type="text"):
            return {"name": name, "type": field_type}

        def list_all_records(self, sheet_id):
            return []

        def delete_records(self, sheet_id, record_ids, *, batch_size=100):
            return 0

        def create_records(self, sheet_id, records, *, batch_size=100):
            attempts["count"] += 1
            for rec in records:
                val = rec["fields"].get(RESUME_LINK_COLUMN)
                if isinstance(val, dict):
                    raise NotableApiError("NOTABLE_MCP_TOOL_ERROR:create_records:INVALID_URL")
            saved.extend(rec["fields"] for rec in records)
            return len(records)

    class _FakeLinks:
        enabled = True

        def url_for(self, candidate):
            return "https://alidocs.dingtalk.com/notable/record?rowId=ROW_1"

    writer = ScreeningNotableWriter("base123", client_factory=lambda: _StrictUrlStringClient())
    report = writer.write_screening_result(
        {"request_id": "REQ-2", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"},
        {"recommendations": [{"candidate_id": "C1", "name": "甲", "readiness": "ready"}]},
        notable_links=_FakeLinks(),
    )
    assert attempts["count"] == 2
    assert report["written"] == 1
    assert saved[0][RESUME_LINK_COLUMN] == "https://alidocs.dingtalk.com/notable/record?rowId=ROW_1"


def test_start_screening_writes_notable_and_swallows_errors(tmp_path: Path) -> None:
    from rn.agent.tools import RecruiterToolKit
    from rn.hiring_requests import HiringRequestRepository
    from rn.resume_screening.decision.policy_registry import PolicyRegistry

    class _BoomWriter:
        enabled = True
        called = 0

        def write_screening_result(self, request, result, *, notable_links=None):
            self.called += 1
            raise RuntimeError("notable down")

    class _FakeScreening:
        def screen_request(self, req):
            return {
                "recommendations": [{"candidate_id": "C1", "name": "甲", "decision": "pass", "readiness": "ready"}],
                "rejected_candidates": [],
                "resume_count": 1,
                "evaluated_count": 1,
            }

    repo = HiringRequestRepository(tmp_path / "req.sqlite3")
    owner = "dingtalk:alice"
    row = repo.create(owner, {"fields": {"position_title": "HRSSC专员", "position_id": 1}})
    rid = row["request_id"]
    repo.update_for_owner(owner, rid, status="JD_READY")

    writer = _BoomWriter()
    tk = RecruiterToolKit(
        request_repo=repo,
        policy_registry=PolicyRegistry(),
        screening_service=_FakeScreening(),
        screening_notable_writer=writer,
    )
    out = tk._start_screening(owner=owner, request_id=rid, side_effects={})
    assert writer.called == 1
    assert out["shown_count"] == 1
    assert out["status"] == "REVIEWING_CANDIDATES"


def test_screening_notable_writer_per_position_sheets_and_overwrite() -> None:
    from rn.notable_sync.screening_sync import ScreeningNotableWriter

    state: dict[str, Any] = {
        "sheets": [],
        "fields": {},
        "records": {},
        "next_sheet": 1,
        "next_rec": 1,
        "deleted_calls": [],
        "fail_create": False,
    }

    class _FakeMultiSheetClient:
        def list_sheets(self):
            return list(state["sheets"])

        def create_sheet(self, name, fields):
            sid = f"S_{state['next_sheet']}"
            state["next_sheet"] += 1
            sheet = {"id": sid, "name": name}
            state["sheets"].append(sheet)
            state["fields"][sid] = list(fields)
            state["records"][sid] = []
            return sheet

        def list_fields(self, sheet_id):
            return list(state["fields"].get(sheet_id, []))

        def create_field(self, sheet_id, name, field_type="text"):
            state["fields"].setdefault(sheet_id, []).append({"name": name, "type": field_type})

        def list_all_records(self, sheet_id):
            return [dict(r) for r in state["records"].get(sheet_id, [])]

        def create_records(self, sheet_id, records, *, batch_size=100):
            if state["fail_create"]:
                raise RuntimeError("create boom")
            for item in records:
                rid = f"R_{state['next_rec']}"
                state["next_rec"] += 1
                state["records"].setdefault(sheet_id, []).append({"id": rid, "fields": item["fields"]})
            return len(records)

        def delete_records(self, sheet_id, record_ids, *, batch_size=100):
            id_set = set(record_ids)
            state["deleted_calls"].append((sheet_id, list(record_ids)))
            before = state["records"].get(sheet_id, [])
            kept = [r for r in before if r["id"] not in id_set]
            state["records"][sheet_id] = kept
            return len(before) - len(kept)

    writer = ScreeningNotableWriter("base123", client_factory=lambda: _FakeMultiSheetClient())

    # 1. HRSSC first run -> creates sheet S_1 with 2 rows
    r1 = writer.write_screening_result(
        {"request_id": "REQ-1", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"},
        {
            "recommendations": [
                {"candidate_id": "C1", "resume_id": "101", "name": "甲", "readiness": "ready", "tag_statuses": [{"name": "社保", "status": "matched"}]},
                {"candidate_id": "C2", "resume_id": "102", "name": "乙", "readiness": "ready", "tag_statuses": [{"name": "社保", "status": "partial"}]},
            ]
        },
    )
    assert r1 == {"written": 2, "deleted": 0, "sheet_name": "筛选结果-HRSSC专员", "sheet_id": "S_1"}
    assert len(state["records"]["S_1"]) == 2

    # 2. Different position -> creates separate sheet S_2 without touching S_1
    r2 = writer.write_screening_result(
        {"request_id": "REQ-2", "position_title": "医学联络官", "owner_staff_id": "dingtalk:bob"},
        {"recommendations": [{"candidate_id": "C3", "resume_id": "201", "name": "丙", "readiness": "ready"}]},
    )
    assert r2 == {"written": 1, "deleted": 0, "sheet_name": "筛选结果-医学联络官", "sheet_id": "S_2"}
    assert [s["name"] for s in state["sheets"]] == ["筛选结果-HRSSC专员", "筛选结果-医学联络官"]
    assert len(state["records"]["S_1"]) == 2
    assert len(state["records"]["S_2"]) == 1

    # 3. Same position re-screened -> reuses S_1, adds new field, writes 1 new row, deletes 2 old rows
    r3 = writer.write_screening_result(
        {"request_id": "REQ-3", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"},
        {
            "recommendations": [
                {
                    "candidate_id": "C4",
                    "resume_id": "104",
                    "name": "丁",
                    "readiness": "ready",
                    "tag_statuses": [{"name": "薪资核算", "status": "matched"}],
                }
            ]
        },
    )
    assert r3 == {"written": 1, "deleted": 2, "sheet_name": "筛选结果-HRSSC专员", "sheet_id": "S_1"}
    assert [f["name"] for f in state["fields"]["S_1"]].count("薪资核算") == 1
    assert [r["fields"]["候选人姓名"] for r in state["records"]["S_1"]] == ["丁"]
    assert [r["fields"]["需求编号"] for r in state["records"]["S_1"]] == ["REQ-3"]
    assert len(state["records"]["S_2"]) == 1

    # 4. Create-then-delete safety: if create_records fails, delete_records is NOT called
    state["deleted_calls"].clear()
    state["fail_create"] = True
    with pytest.raises(RuntimeError, match="create boom"):
        writer.write_screening_result(
            {"request_id": "REQ-4", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"},
            {"recommendations": [{"candidate_id": "C5", "resume_id": "105", "name": "戊", "readiness": "ready"}]},
        )
    assert state["deleted_calls"] == []
    assert [r["fields"]["候选人姓名"] for r in state["records"]["S_1"]] == ["丁"]


def test_resolve_screening_sheet_name_sanitizes_and_fallbacks() -> None:
    from rn.notable_sync.screening_sync import (
        SCREENING_RESULT_SHEET_NAME,
        resolve_screening_sheet_name,
    )

    assert resolve_screening_sheet_name({"position_title": "医学联络官 / MSL: 华东[2026]"}) == "筛选结果-医学联络官 - MSL- 华东-2026"
    long_title = "资深感染领域临床基因检测产品经理及学术支持负责人" * 2
    resolved = resolve_screening_sheet_name({"position_title": long_title})
    assert resolved.startswith("筛选结果-")
    assert len(resolved) <= 40
    assert resolve_screening_sheet_name({"position_title": ""}) == SCREENING_RESULT_SHEET_NAME
    assert resolve_screening_sheet_name({}) == SCREENING_RESULT_SHEET_NAME
    assert resolve_screening_sheet_name({"position_title": " / : [] "}) == SCREENING_RESULT_SHEET_NAME


def test_notable_client_and_mcp_client_delete_records(monkeypatch: pytest.MonkeyPatch) -> None:
    from rn.notable_sync.client import NotableClient
    from rn.notable_sync.mcp_client import McpNotableClient

    # OpenAPI NotableClient.delete_records
    api_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    class _FakeTokenProvider:
        def get_token(self) -> str:
            return "tok"

    api_client = NotableClient("base1", "op1", _FakeTokenProvider())

    def _fake_request(method: str, path: str, *, json_body=None, extra_params=None):
        api_calls.append((method, path, json_body))
        return {"success": True}

    monkeypatch.setattr(api_client, "_request", _fake_request)
    ids = [f"rec_{i}" for i in range(105)] + ["", "   "]
    deleted = api_client.delete_records("sheet_1", ids)
    assert deleted == 105
    assert len(api_calls) == 2
    assert api_calls[0][0] == "POST"
    assert api_calls[0][1] == "/sheets/sheet_1/records/delete"
    assert len(api_calls[0][2]["recordIds"]) == 100
    assert len(api_calls[1][2]["recordIds"]) == 5

    # MCP McpNotableClient.delete_records
    mcp_calls: list[tuple[str, dict[str, Any]]] = []
    mcp_client = McpNotableClient("base1", "https://example.invalid/mcp")

    def _fake_call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        mcp_calls.append((name, arguments))
        return {"batchStatus": "success", "failedCount": 0}

    monkeypatch.setattr(mcp_client, "_call_tool", _fake_call_tool)
    mcp_deleted = mcp_client.delete_records("tbl_1", ids)
    assert mcp_deleted == 105
    assert len(mcp_calls) == 2
    assert mcp_calls[0][0] == "delete_records"
    assert mcp_calls[0][1]["baseId"] == "base1"
    assert mcp_calls[0][1]["tableId"] == "tbl_1"
    assert len(mcp_calls[0][1]["recordIds"]) == 100
    assert len(mcp_calls[1][1]["recordIds"]) == 5


def test_screening_criterion_column_names_bounded_and_deduplicated() -> None:
    from rn.notable_sync.screening_sync import build_screening_result_records

    long_a = "严谨细致及团队合作、表达、沟通协调、逻辑思维与问题解决分析能力"
    long_b = "严谨细致及团队合作、表达、沟通协调、逻辑思维与问题解决分析能力（补充项）"
    cols, records = build_screening_result_records(
        {"request_id": "REQ-1", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"},
        {
            "recommendations": [
                {
                    "candidate_id": "C1",
                    "resume_id": "101",
                    "name": "甲",
                    "readiness": "ready",
                    "tag_statuses": [
                        {"name": long_a, "status": "matched", "evidence": "沟通协调能力强"},
                        {"name": long_b, "status": "partial", "evidence": "补充项部分支撑"},
                    ],
                }
            ]
        },
    )
    assert len(cols) == 2
    assert all(len(c) <= 28 for c in cols)
    assert cols[0] != cols[1]
    assert "沟通协调能力强" in records[0][cols[0]]
    assert "补充项部分支撑" in records[0][cols[1]]


def test_mcp_create_sheet_falls_back_to_single_field_on_batch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from rn.notable_sync.mcp_client import McpNotableClient

    calls: list[tuple[str, list[str]]] = []
    client = McpNotableClient("base1", "https://example.invalid/mcp")

    def _fake_call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "create_table":
            calls.append((name, [f["fieldName"] for f in arguments["fields"]]))
            return {"tableId": "tbl_new"}
        if name == "create_fields":
            names = [f["fieldName"] for f in arguments["fields"]]
            calls.append((name, names))
            if len(names) > 1:
                return {"batchStatus": "failed", "failedCount": len(names)}
            return {"batchStatus": "success", "failedCount": 0}
        raise AssertionError(f"unexpected tool {name}")

    monkeypatch.setattr(client, "_call_tool", _fake_call_tool)
    monkeypatch.setattr("rn.notable_sync.mcp_client.time.sleep", lambda _s: None)
    fields = [{"name": f"字段{i}", "type": "text"} for i in range(18)]
    created = client.create_sheet("筛选结果-测试", fields)
    assert created == {"id": "tbl_new", "name": "筛选结果-测试"}
    assert calls[0] == ("create_table", [f"字段{i}" for i in range(15)])
    assert calls[1] == ("create_fields", ["字段15", "字段16", "字段17"])
    assert calls[2:] == [
        ("create_fields", ["字段15"]),
        ("create_fields", ["字段16"]),
        ("create_fields", ["字段17"]),
    ]


def test_screening_background_fields_and_tier_order() -> None:
    from rn.notable_sync.screening_sync import build_screening_result_records

    _, records = build_screening_result_records(
        {"request_id": "REQ-1", "position_title": "医学联络官", "owner_staff_id": "dingtalk:alice"},
        {
            "recommendations": [
                {
                    "candidate_id": "C2",
                    "resume_id": "102",
                    "name": "二梯队",
                    "final_tier": "T2",
                    "recommendation_order": 1,
                    "summary": {"current_position": "产品专员", "degree": "硕士", "total_work_years": 3.0, "location": "上海"},
                },
                {
                    "candidate_id": "C1",
                    "resume_id": "101",
                    "name": "一梯队",
                    "final_tier": "T1",
                    "recommendation_order": 2,
                    "summary": {"current_position": "医学经理", "degree": "博士", "total_work_years": 4, "location": "杭州"},
                },
            ]
        },
    )
    assert [r["候选人姓名"] for r in records] == ["一梯队", "二梯队"]
    assert [r["推荐顺序"] for r in records] == ["1", "2"]
    assert records[0]["基础背景"] == "医学经理 | 博士 | 4年经验 | 杭州"
    assert records[1]["基础背景"] == "产品专员 | 硕士 | 3年经验 | 上海"


def test_mcp_call_tool_retries_transient_prepare_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from rn.notable_sync.mcp_client import McpNotableClient

    attempts = {"count": 0}

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]):
            self.status_code = 200
            self.headers = {"content-type": "application/json"}
            self._payload = payload
            self.text = "ok"

        def json(self):
            return self._payload

    def _fake_post(url, headers=None, json=None, timeout=None, allow_redirects=False):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"success": False, "code": "PREPARE_CALL_TOOL_ERROR"}}})
        return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"success": True, "data": {"fields": []}}}})

    monkeypatch.setattr("rn.notable_sync.mcp_client.requests.post", _fake_post)
    monkeypatch.setattr("rn.notable_sync.mcp_client.time.sleep", lambda _s: None)
    client = McpNotableClient("base1", "https://example.invalid/mcp")
    assert client.list_fields("tbl_1") == []
    assert attempts["count"] == 2


def test_mcp_call_tool_retries_timeout_only_for_read_only_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from rn.notable_sync.client import NotableApiError
    from rn.notable_sync.mcp_client import McpNotableClient

    calls: list[str] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]):
            self.status_code = 200
            self.headers = {"content-type": "application/json"}
            self._payload = payload
            self.text = "ok"

        def json(self):
            return self._payload

    def _fake_post(url, headers=None, json=None, timeout=None, allow_redirects=False):
        tool = (json or {}).get("params", {}).get("name", "")
        calls.append(tool)
        if tool == "get_fields" and calls.count("get_fields") == 1:
            return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"success": False, "code": "TIMEOUT"}}})
        if tool == "create_records":
            return _FakeResp({"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": {"success": False, "code": "TIMEOUT"}}})
        return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"success": True, "data": {"fields": []}}}})

    monkeypatch.setattr("rn.notable_sync.mcp_client.requests.post", _fake_post)
    monkeypatch.setattr("rn.notable_sync.mcp_client.time.sleep", lambda _s: None)
    client = McpNotableClient("base1", "https://example.invalid/mcp")
    assert client.list_fields("tbl_1") == []
    assert calls.count("get_fields") == 2

    with pytest.raises(NotableApiError, match="TIMEOUT"):
        client._call_tool("create_records", {"baseId": "base1", "tableId": "tbl_1", "records": []})
    assert calls.count("create_records") == 1


def test_notable_client_and_mcp_client_delete_field_and_sheet(monkeypatch: pytest.MonkeyPatch) -> None:
    from rn.notable_sync.client import NotableClient
    from rn.notable_sync.mcp_client import McpNotableClient

    api_calls: list[tuple[str, str]] = []

    class _FakeTokenProvider:
        def get_token(self) -> str:
            return "tok"

    api_client = NotableClient("base1", "op1", _FakeTokenProvider())

    def _fake_request(method: str, path: str, *, json_body=None, extra_params=None):
        api_calls.append((method, path))
        return {"success": True}

    monkeypatch.setattr(api_client, "_request", _fake_request)
    api_client.delete_field("sht_1", "fld_1")
    api_client.delete_sheet("sht_1")
    assert api_calls == [
        ("DELETE", "/sheets/sht_1/fields/fld_1"),
        ("DELETE", "/sheets/sht_1"),
    ]

    mcp_calls: list[tuple[str, dict[str, Any]]] = []
    mcp_client = McpNotableClient("base1", "https://example.invalid/mcp")
    mcp_client._name_to_id["tbl_1"] = {"旧列": "fld_1"}
    mcp_client._id_to_name["tbl_1"] = {"fld_1": "旧列"}

    def _fake_call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        mcp_calls.append((name, arguments))
        return {"ok": True}

    monkeypatch.setattr(mcp_client, "_call_tool", _fake_call_tool)
    mcp_client.delete_field("tbl_1", "fld_1")
    assert "tbl_1" not in mcp_client._name_to_id
    mcp_client._name_to_id["tbl_1"] = {"旧列": "fld_1"}
    mcp_client._id_to_name["tbl_1"] = {"fld_1": "旧列"}
    mcp_client.delete_sheet("tbl_1")
    assert "tbl_1" not in mcp_client._name_to_id
    assert mcp_calls == [
        ("delete_field", {"baseId": "base1", "tableId": "tbl_1", "fieldId": "fld_1"}),
        ("delete_table", {"baseId": "base1", "tableId": "tbl_1"}),
    ]


def test_screening_notable_writer_prunes_stale_columns_and_keeps_suffix_tail() -> None:
    from rn.notable_sync.client import NotableApiError
    from rn.notable_sync.screening_sync import (
        SCREENING_RESULT_PREFIX_COLUMNS,
        SCREENING_RESULT_SUFFIX_COLUMNS,
        ScreeningNotableWriter,
    )

    initial_cols = [
        *[(c, "text") for c in SCREENING_RESULT_PREFIX_COLUMNS],
        ("旧判据A", "text"),
        ("旧判据B", "text"),
        ("保留判据", "text"),
        *SCREENING_RESULT_SUFFIX_COLUMNS,
        ("错位新判据", "text"),
    ]
    state: dict[str, Any] = {
        "fields": [{"id": f"F_{i}", "name": name, "type": ftype} for i, (name, ftype) in enumerate(initial_cols, 1)],
        "next_fid": 100,
        "deleted_fields": [],
        "created_fields": [],
        "records": [{"id": "R_OLD", "fields": {"需求编号": "REQ-OLD"}}],
        "fail_delete_field": False,
    }

    class _Client:
        def list_sheets(self):
            return [{"id": "S_1", "name": "筛选结果-HRSSC专员"}]

        def list_fields(self, sheet_id):
            return [dict(f) for f in state["fields"]]

        def delete_field(self, sheet_id, field_id):
            if state["fail_delete_field"]:
                raise NotableApiError("FORBIDDEN")
            target = next((f for f in state["fields"] if f["id"] == field_id), None)
            if target is not None:
                state["deleted_fields"].append(target["name"])
                state["fields"] = [f for f in state["fields"] if f["id"] != field_id]

        def create_field(self, sheet_id, name, field_type="text"):
            fid = f"F_{state['next_fid']}"
            state["next_fid"] += 1
            state["created_fields"].append(name)
            state["fields"].append({"id": fid, "name": name, "type": field_type})

        def list_all_records(self, sheet_id):
            return [dict(r) for r in state["records"]]

        def create_records(self, sheet_id, records, *, batch_size=100):
            state["records"].extend({"id": f"R_{i}", "fields": item["fields"]} for i, item in enumerate(records, 1))
            return len(records)

        def delete_records(self, sheet_id, record_ids, *, batch_size=100):
            ids = set(record_ids)
            before = len(state["records"])
            state["records"] = [r for r in state["records"] if r["id"] not in ids]
            return before - len(state["records"])

    writer = ScreeningNotableWriter("base123", client_factory=lambda: _Client())
    req = {"request_id": "REQ-NEW", "position_title": "HRSSC专员", "owner_staff_id": "dingtalk:alice"}
    result = {
        "recommendations": [
            {
                "candidate_id": "C1",
                "resume_id": "101",
                "name": "甲",
                "readiness": "ready",
                "tag_statuses": [
                    {"name": "保留判据", "status": "matched", "evidence": "ok"},
                    {"name": "错位新判据", "status": "matched", "evidence": "ok"},
                    {"name": "全新判据", "status": "partial", "evidence": "part"},
                ],
            }
        ]
    }
    report = writer.write_screening_result(req, result)
    assert report == {"written": 1, "deleted": 1, "sheet_name": "筛选结果-HRSSC专员", "sheet_id": "S_1"}
    assert "旧判据A" in state["deleted_fields"]
    assert "旧判据B" in state["deleted_fields"]
    expected_order = [
        *SCREENING_RESULT_PREFIX_COLUMNS,
        "保留判据",
        "错位新判据",
        "全新判据",
        *[c for c, _ in SCREENING_RESULT_SUFFIX_COLUMNS],
    ]
    assert [f["name"] for f in state["fields"]] == expected_order

    # Idempotent rerun: 0 delete_field and 0 create_field calls.
    state["deleted_fields"].clear()
    state["created_fields"].clear()
    writer.write_screening_result(req, result)
    assert state["deleted_fields"] == []
    assert state["created_fields"] == []

    # Graceful fallback when delete_field fails.
    state["fields"].append({"id": "F_STALE", "name": "临时残留列", "type": "text"})
    state["fail_delete_field"] = True
    report2 = writer.write_screening_result(req, result)
    assert report2["written"] == 1


def test_criterion_column_truncation_uses_ellipsis_and_dedups() -> None:
    from rn.notable_sync.screening_sync import _MAX_FIELD_NAME_LEN, build_criterion_column_map

    prefix = "熟悉感染性疾病诊疗路径临床检验流程及体外诊断产品行业规范"
    name1 = prefix + "与临床应用实践经验"
    name2 = prefix + "与多中心学术推广经验"
    cols, name_map = build_criterion_column_map({
        "recommendations": [
            {
                "tag_statuses": [
                    {"name": name1, "status": "matched"},
                    {"name": name2, "status": "partial"},
                    {"name": "短判据", "status": "unknown"},
                ]
            }
        ]
    })
    assert len(cols) == 3
    assert len(set(cols)) == 3
    assert name_map[name1].endswith("…")
    assert len(name_map[name1]) <= _MAX_FIELD_NAME_LEN
    assert "…" in name_map[name2]
    assert len(name_map[name2]) <= _MAX_FIELD_NAME_LEN
    assert name_map["短判据"] == "短判据"
