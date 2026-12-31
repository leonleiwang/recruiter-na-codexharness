"""DingTalk AI 表格 (Notable) Streamable HTTP MCP client.

Uses personal/API-key MCP endpoints (no unionId/operatorId required).
Never logs or embeds MCP URLs, API keys, or candidate record payloads in errors.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

from rn.notable_sync.client import NotableApiError, _safe_error_code

_MAX_FIELDS_PER_CALL = 15
_PRE_EXEC_RETRY_CODES = frozenset({
    "PREPARE_CALL_TOOL_ERROR",
    "RATE_LIMIT",
    "TOO_MANY_REQUESTS",
    "SERVICE_UNAVAILABLE",
})
_READ_ONLY_RETRY_CODES = frozenset({
    "TIMEOUT",
    "INTERNAL_ERROR",
})
_READ_ONLY_TOOLS = frozenset({
    "get_base",
    "get_fields",
    "query_records",
})


class McpNotableClient:
    """Drop-in replacement for NotableClient backed by DingTalk Notable MCP."""

    def __init__(
        self,
        base_id: str,
        mcp_url: str,
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.base_id = str(base_id or "").strip()
        self._mcp_url = str(mcp_url or "").strip()
        self._timeout = float(timeout_seconds)
        if not self.base_id or not self._mcp_url:
            raise NotableApiError("NOTABLE_MCP_CONFIG_MISSING")
        self._seq = 0
        self._name_to_id: dict[str, dict[str, str]] = {}
        self._id_to_name: dict[str, dict[str, str]] = {}

    def _parse_rpc_payload(self, resp: requests.Response) -> dict[str, Any]:
        content_type = (resp.headers.get("content-type") or "").lower()
        text = resp.text or ""
        if "text/event-stream" in content_type:
            for line in text.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            return parsed
            raise ValueError("empty sse payload")
        parsed = resp.json()
        if not isinstance(parsed, dict):
            raise ValueError("non-object json payload")
        return parsed

    def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        body = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        backoffs = (0.5, 1.5)
        last_err: NotableApiError | None = None
        payload: dict[str, Any] | None = None
        for attempt in range(len(backoffs) + 1):
            try:
                resp = requests.post(
                    self._mcp_url,
                    headers=headers,
                    json=body,
                    timeout=self._timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                last_err = NotableApiError(f"NOTABLE_MCP_NETWORK_ERROR:{type(exc).__name__}")
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise last_err from None
            if resp.status_code in {429, 500, 502, 503, 504}:
                last_err = NotableApiError(f"NOTABLE_MCP_HTTP_{resp.status_code}")
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise last_err
            if resp.status_code >= 400:
                raise NotableApiError(f"NOTABLE_MCP_HTTP_{resp.status_code}")
            try:
                payload = self._parse_rpc_payload(resp)
            except ValueError:
                raise NotableApiError("NOTABLE_MCP_INVALID_JSON") from None

            if "error" in payload and payload["error"] is not None:
                err_obj = payload["error"]
                err_code = _safe_error_code(err_obj.get("code") if isinstance(err_obj, dict) else err_obj)
                raise NotableApiError(f"NOTABLE_MCP_RPC_ERROR_{err_code or 'UNKNOWN'}")

            result = payload.get("result")
            if not isinstance(result, dict):
                return {}

            sc = result.get("structuredContent")
            if not isinstance(sc, dict):
                sc = {}
                content = result.get("content")
                if isinstance(content, list) and content:
                    first = content[0]
                    if isinstance(first, dict) and isinstance(first.get("text"), str):
                        try:
                            parsed_text = json.loads(first["text"])
                            if isinstance(parsed_text, dict):
                                sc = parsed_text
                        except ValueError:
                            sc = {}

            status_val = str(sc.get("status") or "").strip().lower()
            err_val = sc.get("error")
            has_error_obj = bool(err_val) if not isinstance(err_val, (int, float)) else False
            if (
                result.get("isError")
                or sc.get("success") is False
                or (status_val and status_val not in {"success", "ok"})
                or has_error_obj
            ):
                raw_code = sc.get("code") or sc.get("errorCode")
                if not raw_code and isinstance(err_val, dict):
                    raw_code = err_val.get("code") or err_val.get("errorCode")
                code = _safe_error_code(raw_code)
                suffix = f":{code}" if code else ""
                err = NotableApiError(f"NOTABLE_MCP_TOOL_ERROR:{name}{suffix}")
                code_upper = code.upper()
                can_retry = code_upper in _PRE_EXEC_RETRY_CODES or (
                    name in _READ_ONLY_TOOLS and code_upper in _READ_ONLY_RETRY_CODES
                )
                if can_retry and attempt < len(backoffs):
                    last_err = err
                    time.sleep(backoffs[attempt])
                    continue
                raise err

            data = sc.get("data")
            return data if isinstance(data, dict) else sc

        raise last_err or NotableApiError("NOTABLE_MCP_UNKNOWN_ERROR")

    def _assert_batch_ok(self, tool_name: str, data: dict[str, Any]) -> None:
        batch_status = str(data.get("batchStatus") or "").strip().lower()
        failed_count = int(data.get("failedCount") or 0)
        if failed_count > 0 or (batch_status and batch_status not in {"success", "ok"}):
            raw_detail = data.get("errorCode") or data.get("code")
            if not raw_detail:
                for key in ("results", "errors", "failedItems"):
                    items = data.get(key)
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        err_val = item.get("errorCode") or item.get("code")
                        if not err_val and isinstance(item.get("error"), dict):
                            err_val = item["error"].get("code") or item["error"].get("errorCode")
                        elif not err_val and isinstance(item.get("error"), str):
                            err_val = item.get("error")
                        if err_val:
                            raw_detail = err_val
                            break
                    if raw_detail:
                        break
            detail = _safe_error_code(raw_detail)
            suffix = f":{detail}" if detail else ""
            raise NotableApiError(
                f"NOTABLE_MCP_BATCH_FAILED:{tool_name}:failed={failed_count}:{_safe_error_code(batch_status) or 'error'}{suffix}"
            )

    def _clear_field_cache(self, sheet_id: str) -> None:
        self._name_to_id.pop(sheet_id, None)
        self._id_to_name.pop(sheet_id, None)

    def _ensure_field_maps(self, sheet_id: str) -> tuple[dict[str, str], dict[str, str]]:
        if sheet_id not in self._name_to_id or sheet_id not in self._id_to_name:
            self.list_fields(sheet_id)
        return self._name_to_id.get(sheet_id, {}), self._id_to_name.get(sheet_id, {})

    def list_sheets(self) -> list[dict[str, Any]]:
        data = self._call_tool("get_base", {"baseId": self.base_id})
        tables = data.get("tables") or []
        return [
            {
                "id": str(t.get("tableId") or "").strip(),
                "name": str(t.get("tableName") or "").strip(),
            }
            for t in tables
            if isinstance(t, dict)
        ]

    def create_sheet(self, name: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
        converted = [
            {
                "fieldName": str(f.get("fieldName") or f.get("name") or "").strip(),
                "type": str(f.get("type") or "text").strip(),
            }
            for f in fields
            if str(f.get("fieldName") or f.get("name") or "").strip()
        ]
        first_chunk = converted[:_MAX_FIELDS_PER_CALL]
        data = self._call_tool(
            "create_table",
            {
                "baseId": self.base_id,
                "tableName": name,
                "fields": first_chunk,
            },
        )
        table_obj = data.get("table") if isinstance(data.get("table"), dict) else {}
        table_id = str(data.get("tableId") or table_obj.get("tableId") or "").strip()
        if not table_id:
            for sheet in self.list_sheets():
                if sheet.get("name") == name and sheet.get("id"):
                    table_id = sheet["id"]
                    break
        if not table_id:
            raise NotableApiError(f"NOTABLE_MCP_TABLE_ID_MISSING:{_safe_error_code(name) or 'table'}")

        remaining = converted[_MAX_FIELDS_PER_CALL:]
        for idx in range(0, len(remaining), _MAX_FIELDS_PER_CALL):
            chunk = remaining[idx: idx + _MAX_FIELDS_PER_CALL]
            try:
                res_data = self._call_tool(
                    "create_fields",
                    {
                        "baseId": self.base_id,
                        "tableId": table_id,
                        "fields": chunk,
                    },
                )
                self._assert_batch_ok("create_fields", res_data)
            except NotableApiError:
                if len(chunk) <= 1:
                    raise
                time.sleep(0.5)
                for field_def in chunk:
                    single_res = self._call_tool(
                        "create_fields",
                        {
                            "baseId": self.base_id,
                            "tableId": table_id,
                            "fields": [field_def],
                        },
                    )
                    self._assert_batch_ok("create_fields", single_res)

        self._clear_field_cache(table_id)
        return {"id": table_id, "name": name}

    def delete_sheet(self, sheet_id: str) -> dict[str, Any]:
        sid = str(sheet_id or "").strip()
        if not sid:
            raise NotableApiError("NOTABLE_MCP_TABLE_ID_MISSING")
        data = self._call_tool(
            "delete_table",
            {"baseId": self.base_id, "tableId": sid},
        )
        self._clear_field_cache(sid)
        return data

    def list_fields(self, sheet_id: str) -> list[dict[str, Any]]:
        data = self._call_tool(
            "get_fields",
            {"baseId": self.base_id, "tableId": sheet_id},
        )
        raw_fields = data.get("fields") or []
        name_to_id: dict[str, str] = {}
        id_to_name: dict[str, str] = {}
        out: list[dict[str, Any]] = []
        for f in raw_fields:
            if not isinstance(f, dict):
                continue
            fid = str(f.get("fieldId") or "").strip()
            fname = str(f.get("fieldName") or "").strip()
            ftype = str(f.get("type") or "text").strip()
            if fid and fname:
                name_to_id[fname] = fid
                id_to_name[fid] = fname
            out.append({"id": fid, "name": fname, "type": ftype})
        self._name_to_id[sheet_id] = name_to_id
        self._id_to_name[sheet_id] = id_to_name
        return out

    def create_field(self, sheet_id: str, name: str, field_type: str = "text") -> dict[str, Any]:
        res_data = self._call_tool(
            "create_fields",
            {
                "baseId": self.base_id,
                "tableId": sheet_id,
                "fields": [{"fieldName": name, "type": field_type}],
            },
        )
        self._assert_batch_ok("create_fields", res_data)
        self._clear_field_cache(sheet_id)
        return {"name": name, "type": field_type}

    def delete_field(self, sheet_id: str, field_id: str) -> dict[str, Any]:
        fid = str(field_id or "").strip()
        if not fid:
            raise NotableApiError("NOTABLE_MCP_FIELD_ID_MISSING")
        data = self._call_tool(
            "delete_field",
            {
                "baseId": self.base_id,
                "tableId": sheet_id,
                "fieldId": fid,
            },
        )
        self._clear_field_cache(sheet_id)
        return data

    def list_all_records(self, sheet_id: str, *, max_results: int = 100) -> list[dict[str, Any]]:
        _, id_to_name = self._ensure_field_maps(sheet_id)
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        limit = max(1, min(100, int(max_results)))
        while True:
            args: dict[str, Any] = {
                "baseId": self.base_id,
                "tableId": sheet_id,
                "limit": limit,
            }
            if cursor:
                args["cursor"] = cursor
            data = self._call_tool("query_records", args)
            rows = data.get("records") or []
            for rec in rows:
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("recordId") or "").strip()
                cells = rec.get("cells") or {}
                fields = {
                    id_to_name[fid]: val
                    for fid, val in cells.items()
                    if fid in id_to_name
                } if isinstance(cells, dict) else {}
                out.append({"id": rid, "fields": fields})
            next_cursor = str(data.get("nextCursor") or "").strip()
            if not next_cursor or next_cursor.startswith("error-v1:"):
                break
            cursor = next_cursor
        return out

    def create_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        name_to_id, _ = self._ensure_field_maps(sheet_id)
        total = 0
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(records), step):
            chunk = records[idx: idx + step]
            payload_chunk = [
                {
                    "cells": {
                        name_to_id[k]: v
                        for k, v in (item.get("fields") or {}).items()
                        if k in name_to_id
                    }
                }
                for item in chunk
            ]
            res_data = self._call_tool(
                "create_records",
                {
                    "baseId": self.base_id,
                    "tableId": sheet_id,
                    "records": payload_chunk,
                },
            )
            self._assert_batch_ok("create_records", res_data)
            new_ids = res_data.get("newRecordIds")
            if isinstance(new_ids, list) and len(new_ids) != len(chunk):
                raise NotableApiError(
                    f"NOTABLE_MCP_CREATE_COUNT_MISMATCH:expected={len(chunk)}:actual={len(new_ids)}"
                )
            total += len(chunk)
        return total

    def update_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        name_to_id, _ = self._ensure_field_maps(sheet_id)
        total = 0
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(records), step):
            chunk = records[idx: idx + step]
            payload_chunk = [
                {
                    "recordId": str(item.get("id") or "").strip(),
                    "cells": {
                        name_to_id[k]: v
                        for k, v in (item.get("fields") or {}).items()
                        if k in name_to_id
                    },
                }
                for item in chunk
            ]
            res_data = self._call_tool(
                "update_records",
                {
                    "baseId": self.base_id,
                    "tableId": sheet_id,
                    "records": payload_chunk,
                },
            )
            self._assert_batch_ok("update_records", res_data)
            total += len(chunk)
        return total

    def delete_records(self, sheet_id: str, record_ids: list[str], *, batch_size: int = 100) -> int:
        ids = [str(rid or "").strip() for rid in record_ids if str(rid or "").strip()]
        total = 0
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(ids), step):
            chunk = ids[idx: idx + step]
            res_data = self._call_tool(
                "delete_records",
                {
                    "baseId": self.base_id,
                    "tableId": sheet_id,
                    "recordIds": chunk,
                },
            )
            self._assert_batch_ok("delete_records", res_data)
            total += len(chunk)
        return total

    def upload_attachment(
        self,
        file_path: Path | str,
        file_name: str,
        mime_type: str | None = None,
    ) -> str:
        """Upload a local file via prepare_attachment_upload + OSS PUT and return fileToken."""
        path = Path(file_path)
        data = path.read_bytes()
        if not data:
            raise NotableApiError("NOTABLE_ATTACHMENT_EMPTY")

        clean_name = Path(str(file_name or path.name)).name.strip()
        if not clean_name:
            clean_name = f"{path.stem or 'resume'}.pdf"
        elif "." not in clean_name:
            clean_name = f"{clean_name}.pdf"

        prep_args: dict[str, Any] = {
            "baseId": self.base_id,
            "fileName": clean_name,
            "size": len(data),
        }
        clean_mime = str(mime_type or "").strip()
        if clean_mime:
            prep_args["mimeType"] = clean_mime

        prep = self._call_tool("prepare_attachment_upload", prep_args)
        upload_url = str(prep.get("uploadUrl") or "").strip()
        file_token = str(prep.get("fileToken") or "").strip()
        raw_headers = prep.get("uploadHeaders")
        upload_headers = (
            {str(k): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )
        if not upload_url or not file_token:
            raise NotableApiError("NOTABLE_ATTACHMENT_PREPARE_INVALID")

        put_timeout = max(60.0, self._timeout)
        last_err: NotableApiError | None = None
        for attempt in range(2):
            try:
                resp = requests.put(
                    upload_url,
                    headers=upload_headers,
                    data=data,
                    timeout=put_timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                last_err = NotableApiError(f"NOTABLE_ATTACHMENT_PUT_NETWORK_ERROR:{type(exc).__name__}")
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                raise last_err from None
            if resp.status_code in {429, 500, 502, 503, 504}:
                last_err = NotableApiError(f"NOTABLE_ATTACHMENT_PUT_HTTP_{resp.status_code}")
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                raise last_err
            if resp.status_code >= 400:
                raise NotableApiError(f"NOTABLE_ATTACHMENT_PUT_HTTP_{resp.status_code}")
            return file_token
        raise last_err or NotableApiError("NOTABLE_ATTACHMENT_PUT_FAILED")
