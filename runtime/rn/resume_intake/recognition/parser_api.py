"""ResumeSDK through Alibaba Cloud Marketplace."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Mapping

import requests


ENDPOINT = "https://resumesdk.market.alicloudapi.com/ResumeParser"
MAX_REQUEST_BYTES = 8_000_000
MAX_RESPONSE_BYTES = 16_000_000
REQUEST_OPTIONS = {"version": 0, "need_avatar": 0}


class ParserConfigurationError(ValueError):
    """Safe error containing no credential or resume data."""


@dataclass(frozen=True)
class ParserConfig:
    endpoint: str
    appcode: str = field(repr=False)
    unit_price_cny: Decimal | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ParserConfig:
        endpoint = env.get("RN_RESUME_PARSER_URL", "").strip()
        appcode = env.get("RN_RESUME_PARSER_APPCODE", "").strip()
        if not endpoint:
            raise ParserConfigurationError("PARSER_ENDPOINT_MISSING")
        if endpoint != ENDPOINT:
            raise ParserConfigurationError("PARSER_ENDPOINT_UNVERIFIED")
        if not appcode:
            raise ParserConfigurationError("PARSER_APPCODE_MISSING")
        if not appcode.isascii() or any(not char.isprintable() or char.isspace() for char in appcode):
            raise ParserConfigurationError("PARSER_APPCODE_INVALID")
        raw_price = env.get("RN_RESUME_PARSER_UNIT_PRICE_CNY", "").strip()
        try:
            price = Decimal(raw_price) if raw_price else None
        except InvalidOperation:
            raise ParserConfigurationError("PARSER_PRICE_INVALID") from None
        if price is not None and (not price.is_finite() or price < 0):
            raise ParserConfigurationError("PARSER_PRICE_INVALID")
        return cls(endpoint, appcode, price)


@dataclass(frozen=True)
class ParseAttempt:
    status: str
    http_status: int | None = None
    provider_code: int | None = None
    raw: bytes | None = field(default=None, repr=False)
    wait_seconds: int | None = None


RETRYABLE = {"rate_limited", "connect_timeout"}


def cache_key(config: ParserConfig, digest: str, fmt: str) -> str:
    profile = json.dumps(
        ["resumesdk-market/1", config.endpoint, REQUEST_OPTIONS, fmt, digest], sort_keys=True,
    )
    return hashlib.sha256(profile.encode("ascii")).hexdigest()


def request_body(payload: bytes, digest: str, fmt: str) -> bytes:
    # ResumeSDK needs the format suffix. A synthetic filename keeps the mailbox filename local.
    return json.dumps({
        "file_name": f"resume-{digest[:16]}.{fmt}",
        "file_cont": base64.b64encode(payload).decode("ascii"),
        **REQUEST_OPTIONS,
    }, separators=(",", ":")).encode("ascii")


def result_body(raw: bytes) -> dict:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("PARSER_INVALID_JSON")
    return value


def _classify(raw: bytes) -> ParseAttempt:
    try:
        data = result_body(raw)
        status = data.get("status")
        code = status.get("code") if isinstance(status, dict) else None
    except (ValueError, RecursionError):
        code = None
    if type(code) is not int:
        return ParseAttempt("invalid_response", 200, raw=raw)
    if code != 200:
        return ParseAttempt("provider_error", 200, code, raw)
    if not isinstance(data.get("result"), dict):
        return ParseAttempt("invalid_response", 200, code, raw)
    return ParseAttempt("success", 200, code, raw)


class ResumeParserClient:
    def __init__(self, config: ParserConfig, session: requests.Session):
        self.config = config
        self.session = session

    def send(self, body: bytes) -> ParseAttempt:
        try:
            with self.session.post(
                self.config.endpoint,
                data=body,
                headers={"Authorization": f"APPCODE {self.config.appcode}", "Content-Type": "application/json"},
                timeout=(5, 45),
                verify=True,
                allow_redirects=False,
                stream=True,
            ) as response:
                http = response.status_code
                if http == 429:
                    wait = response.headers.get("Retry-After", "")
                    delay = int(wait) if wait.isdecimal() and len(wait) <= 5 else (31 if wait else None)
                    return ParseAttempt("rate_limited", http, wait_seconds=delay)
                if http != 200:
                    return ParseAttempt("remote_unknown" if http >= 500 else "http_error", http)
                raw = bytearray()
                for chunk in response.iter_content(65536):
                    if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        return ParseAttempt("response_too_large", http)
                    raw.extend(chunk)
                return _classify(bytes(raw))
        except requests.ConnectTimeout:
            return ParseAttempt("connect_timeout")
        except requests.RequestException:
            # After a transport error the provider may already have accepted the request.
            return ParseAttempt("remote_unknown")
