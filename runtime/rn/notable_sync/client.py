"""DingTalk Notable (AI 表格) OpenAPI v1.0 client.

Never logs access tokens, app secrets, or candidate record payloads.
"""
from __future__ import annotations

import re
import time
from typing import Any

import requests

_DINGTALK_API_BASE = "https://api.dingtalk.com"
_DINGTALK_OAPI_BASE = "https://oapi.dingtalk.com"


def _safe_error_code(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "", raw)
    return cleaned[:80]


class NotableApiError(RuntimeError):
    """Safe, PII-free error code raised on DingTalk Notable API failures."""


class DingTalkTokenProvider:
    """Fetches and caches an enterprise internal app access token."""

    def __init__(self, client_id: str, client_secret: str, *, timeout_seconds: float = 15.0) -> None:
        self._client_id = str(client_id or "").strip()
        self._client_secret = str(client_secret or "").strip()
        self._timeout = float(timeout_seconds)
        self._token = ""
        self._expires_at = 0.0

    def get_token(self) -> str:
        if not self._client_id or not self._client_secret:
            raise NotableApiError("DINGTALK_CREDENTIALS_MISSING")
        now = time.monotonic()
        if self._token and now < self._expires_at:
            return self._token
        try:
            resp = requests.post(
                f"{_DINGTALK_API_BASE}/v1.0/oauth2/accessToken",
                json={"appKey": self._client_id, "appSecret": self._client_secret},
                timeout=self._timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise NotableApiError(f"DINGTALK_TOKEN_NETWORK_ERROR:{type(exc).__name__}") from None
        if resp.status_code >= 400:
            raise NotableApiError(f"DINGTALK_TOKEN_HTTP_{resp.status_code}")
        try:
            data = resp.json()
        except ValueError:
            raise NotableApiError("DINGTALK_TOKEN_INVALID_JSON") from None
        token = str(data.get("accessToken") or "").strip()
        if not token:
            raise NotableApiError("DINGTALK_TOKEN_EMPTY")
        expire_in = int(data.get("expireIn") or 7200)
        self._token = token
        self._expires_at = now + max(60, expire_in - 120)
        return self._token


def resolve_union_id(
    staff_id: str,
    token_provider: DingTalkTokenProvider,
    *,
    timeout_seconds: float = 15.0,
) -> str:
    """Resolve a DingTalk userId/staffId to unionId via topapi/v2/user/get."""
    userid = str(staff_id or "").strip()
    if not userid:
        raise NotableApiError("DINGTALK_STAFF_ID_MISSING")
    try:
        resp = requests.post(
            f"{_DINGTALK_OAPI_BASE}/topapi/v2/user/get",
            params={"access_token": token_provider.get_token()},
            json={"userid": userid},
            timeout=float(timeout_seconds),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise NotableApiError(f"DINGTALK_USER_NETWORK_ERROR:{type(exc).__name__}") from None
    if resp.status_code >= 400:
        raise NotableApiError(f"DINGTALK_USER_HTTP_{resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise NotableApiError("DINGTALK_USER_INVALID_JSON") from None
    if not isinstance(data, dict):
        raise NotableApiError("DINGTALK_USER_INVALID_JSON")
    errcode = data.get("errcode", 0)
    if errcode not in (0, "0", None):
        sub_code = _safe_error_code(data.get("sub_code"))
        suffix = f":{sub_code}" if sub_code else ""
        raise NotableApiError(f"DINGTALK_USER_GET_ERRCODE_{errcode}{suffix}")
    result = data.get("result")
    unionid = str((result.get("unionid") if isinstance(result, dict) else "") or "").strip()
    if not unionid:
        raise NotableApiError("DINGTALK_USER_UNIONID_EMPTY")
    return unionid


class NotableClient:
    """Minimal client for DingTalk AI 表格 (Notable) sheets, fields, and records."""

    def __init__(
        self,
        base_id: str,
        operator_id: str,
        token_provider: DingTalkTokenProvider,
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.base_id = str(base_id or "").strip()
        self.operator_id = str(operator_id or "").strip()
        self._token_provider = token_provider
        self._timeout = float(timeout_seconds)
        if not self.base_id or not self.operator_id:
            raise NotableApiError("NOTABLE_TARGET_CONFIG_MISSING")

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        extra_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{_DINGTALK_API_BASE}/v1.0/notable/bases/{self.base_id}{path}"
        params = {"operatorId": self.operator_id, **(extra_params or {})}
        backoffs = (0.5, 1.5)
        last_err: NotableApiError | None = None
        for attempt in range(len(backoffs) + 1):
            headers = {
                "x-acs-dingtalk-access-token": self._token_provider.get_token(),
                "Content-Type": "application/json",
            }
            try:
                resp = requests.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    json=json_body,
                    timeout=self._timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                last_err = NotableApiError(f"NOTABLE_NETWORK_ERROR:{type(exc).__name__}")
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise last_err from None
            if resp.status_code in {429, 500, 502, 503, 504}:
                last_err = NotableApiError(f"NOTABLE_HTTP_{resp.status_code}")
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise last_err
            if resp.status_code >= 400:
                code = ""
                try:
                    err_data = resp.json()
                    if isinstance(err_data, dict):
                        code = _safe_error_code(err_data.get("code"))
                except ValueError:
                    code = ""
                suffix = f":{code}" if code else ""
                raise NotableApiError(f"NOTABLE_HTTP_{resp.status_code}{suffix}")
            if not resp.text.strip():
                return {}
            try:
                data = resp.json()
            except ValueError:
                raise NotableApiError("NOTABLE_INVALID_JSON") from None
            return data if isinstance(data, dict) else {}
        raise last_err or NotableApiError("NOTABLE_UNKNOWN_ERROR")

    def list_sheets(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/sheets")
        return list(data.get("value") or [])

    def create_sheet(self, name: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
        return self._request("POST", "/sheets", json_body={"name": name, "fields": fields})

    def delete_sheet(self, sheet_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/sheets/{sheet_id}")

    def list_fields(self, sheet_id: str) -> list[dict[str, Any]]:
        data = self._request("GET", f"/sheets/{sheet_id}/fields")
        return list(data.get("value") or [])

    def create_field(self, sheet_id: str, name: str, field_type: str = "text") -> dict[str, Any]:
        return self._request(
            "POST",
            f"/sheets/{sheet_id}/fields",
            json_body={"name": name, "type": field_type, "property": {}},
        )

    def delete_field(self, sheet_id: str, field_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/sheets/{sheet_id}/fields/{field_id}")

    def list_all_records(self, sheet_id: str, *, max_results: int = 100) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        next_token: str | None = None
        while True:
            body: dict[str, Any] = {"maxResults": max(1, min(100, int(max_results)))}
            if next_token:
                body["nextToken"] = next_token
            data = self._request("POST", f"/sheets/{sheet_id}/records/list", json_body=body)
            rows = list(data.get("records") or [])
            out.extend(rows)
            next_token = data.get("nextToken") if data.get("hasMore") else None
            if not next_token:
                break
        return out

    def create_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        total = 0
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(records), step):
            chunk = records[idx: idx + step]
            self._request("POST", f"/sheets/{sheet_id}/records", json_body={"records": chunk})
            total += len(chunk)
        return total

    def update_records(self, sheet_id: str, records: list[dict[str, Any]], *, batch_size: int = 100) -> int:
        total = 0
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(records), step):
            chunk = records[idx: idx + step]
            self._request("PUT", f"/sheets/{sheet_id}/records", json_body={"records": chunk})
            total += len(chunk)
        return total

    def delete_records(self, sheet_id: str, record_ids: list[str], *, batch_size: int = 100) -> int:
        ids = [str(rid or "").strip() for rid in record_ids if str(rid or "").strip()]
        total = 0
        step = max(1, min(100, int(batch_size)))
        for idx in range(0, len(ids), step):
            chunk = ids[idx: idx + step]
            self._request("POST", f"/sheets/{sheet_id}/records/delete", json_body={"recordIds": chunk})
            total += len(chunk)
        return total
