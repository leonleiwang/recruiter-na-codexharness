"""新主链路运行配置与结构化模型调用边界（§11）。

复用 match.llm.providers 的 StructuredModel 协议与异常类型，
但采用独立 RunConfig（支持显式 network_authorized / text_authorized 与双层预算）。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from math import isfinite
from time import monotonic, sleep
from typing import Any, Callable

from match.llm.providers import (
    ProviderConnectionError,
    ProviderHTTPError,
    ProviderInvalidOutput,
    ProviderUnavailable,
    StructuredModel,
)

from .contracts import (
    POLICY_DRAFT_SCHEMA_VERSION,
    REVIEW_MODES,
    PolicyEvidenceError,
    canonical_json,
    parse_strict_json,
    sha256_json,
    validate_opaque_id,
)

_CACHE_MODES = ("off", "read_only", "read_write")


@dataclass(frozen=True)
class RunConfig:
    """Policy 草稿构建或全文证据核验的运行配置。"""

    provider_id: str = "offline"
    model_id: str = "offline"
    model_version: str | None = None
    prompt_version: str = "policy-draft/1.1"
    schema_version: str = POLICY_DRAFT_SCHEMA_VERSION
    mode: str | None = None
    temperature: float | None = None
    timeout_seconds: float = 30.0
    max_retries: int = 0
    max_input_chars: int = 20000
    max_output_tokens: int | None = None
    call_budget: int | None = None
    network_authorized: bool = False
    text_authorized: bool = False
    cache_mode: str = "off"
    capture_raw: bool = False
    response_format_mode: str | None = None
    verification_passes: int | None = None

    def __post_init__(self) -> None:
        validate_opaque_id(self.provider_id, "provider_id")
        validate_opaque_id(self.model_id, "model_id")
        if self.model_version is not None:
            validate_opaque_id(self.model_version, "model_version")
        if not isinstance(self.prompt_version, str) or not self.prompt_version.strip():
            raise PolicyEvidenceError("SCHEMA_INVALID", "prompt_version 必须是非空字符串")
        if not isinstance(self.schema_version, str) or not self.schema_version.strip():
            raise PolicyEvidenceError("SCHEMA_INVALID", "schema_version 必须是非空字符串")
        if self.mode is not None and self.mode not in REVIEW_MODES:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"mode 必须是 binary/ternary/None，当前: {self.mode!r}")
        if self.temperature is not None:
            if type(self.temperature) not in (int, float) or not isfinite(self.temperature) or not (0.0 <= self.temperature <= 2.0):
                raise PolicyEvidenceError("SCHEMA_INVALID", "temperature 必须是 [0.0, 2.0] 的有限数值")
        if type(self.timeout_seconds) not in (int, float) or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise PolicyEvidenceError("SCHEMA_INVALID", "timeout_seconds 必须是有限正数")
        for field_name, minimum in (("max_retries", 0), ("max_input_chars", 1)):
            val = getattr(self, field_name)
            if type(val) is not int or val < minimum:
                raise PolicyEvidenceError("SCHEMA_INVALID", f"{field_name} 必须是 >= {minimum} 的整数")
        if self.call_budget is not None and (type(self.call_budget) is not int or self.call_budget < 0):
            raise PolicyEvidenceError("SCHEMA_INVALID", "call_budget must be a non-negative integer or null")
        if self.verification_passes is not None and (
            type(self.verification_passes) is not int or self.verification_passes not in (1, 2)
        ):
            raise PolicyEvidenceError("SCHEMA_INVALID", "verification_passes must be 1, 2 or null")
        if self.max_output_tokens is not None and (type(self.max_output_tokens) is not int or self.max_output_tokens < 1):
            raise PolicyEvidenceError("SCHEMA_INVALID", "max_output_tokens 必须为 null 或 >= 1 的整数")
        for flag in ("network_authorized", "text_authorized", "capture_raw"):
            if type(getattr(self, flag)) is not bool:
                raise PolicyEvidenceError("SCHEMA_INVALID", f"{flag} 必须是布尔值")
        if self.cache_mode not in _CACHE_MODES:
            raise PolicyEvidenceError("SCHEMA_INVALID", f"cache_mode 非法: {self.cache_mode!r}")
        if self.response_format_mode not in (None, "json_schema", "prompt_only"):
            raise PolicyEvidenceError("SCHEMA_INVALID", "response_format_mode 必须为 json_schema、prompt_only 或 null")

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["call_budget"] = self.request_budget
        if self.verification_passes != 2:
            result.pop("verification_passes")
        if self.response_format_mode is None:
            result.pop("response_format_mode")
        return result

    @property
    def request_budget(self) -> int:
        if self.call_budget is not None:
            return self.call_budget
        return 2 * (self.max_retries + 1) if self.verification_passes == 2 else 1

    def config_sha256(self) -> str:
        return sha256_json(self.to_dict())


def invoke_structured_model(
    model: StructuredModel | None,
    task: str,
    payload: dict[str, Any],
    schema: dict[str, Any],
    config: RunConfig,
    *,
    on_output: Callable[[Any], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """受控调用结构化模型：强校验授权、输入预算、超时、重试与严格 JSON 输出。

    成功返回 ``(parsed_json_obj, call_meta)``；失败抛出带标准错误码的 ``PolicyEvidenceError``。
    """
    if model is None:
        raise PolicyEvidenceError("MODEL_UNAVAILABLE", "未提供可用的 StructuredModel 实例")

    uses_network = getattr(model, "uses_network", None)
    if uses_network is not False:
        if uses_network is not True or not config.network_authorized:
            raise PolicyEvidenceError("AUTH_REQUIRED", "联网模型调用需要显式启用 network_authorized=True")
        if not config.text_authorized:
            raise PolicyEvidenceError("AUTH_REQUIRED", "联网送模需要显式确认 text_authorized=True")

    serialized_len = len(canonical_json(payload))
    if serialized_len > config.max_input_chars:
        raise PolicyEvidenceError(
            "INPUT_BUDGET_EXCEEDED",
            f"输入字符数 {serialized_len} 超过预算上限 {config.max_input_chars}",
            details={"input_chars": serialized_len, "max_input_chars": config.max_input_chars},
        )

    max_attempts = min(config.request_budget, config.max_retries + 1)
    if max_attempts <= 0:
        raise PolicyEvidenceError("INPUT_BUDGET_EXCEEDED", "call_budget 为 0，禁止发起模型调用")

    attempts = 0
    last_timeout = False
    started_all = monotonic()

    max_requests = max(1, int(getattr(model, "max_requests_per_generate", 1) or 1))
    attempt_wall_limit = config.timeout_seconds * max_requests

    while attempts < max_attempts:
        attempts += 1
        started = monotonic()
        try:
            raw = model.generate(
                task,
                deepcopy(payload),
                deepcopy(schema),
                timeout_seconds=config.timeout_seconds,
            )
            if monotonic() - started >= attempt_wall_limit:
                raise TimeoutError("模型调用超过配置超时时间")
        except TimeoutError:
            last_timeout = True
            continue
        except ProviderHTTPError as exc:
            if exc.status_code in (429, 500, 502, 503, 504) and attempts < max_attempts:
                continue
            raise PolicyEvidenceError(
                "MODEL_UNAVAILABLE",
                f"模型 HTTP 错误 (status={exc.status_code})",
                details={"http_status": exc.status_code, "attempts": attempts},
            ) from None
        except ProviderInvalidOutput as exc:
            if on_output is not None and exc.raw_output is not None:
                on_output(exc.raw_output)
            raise PolicyEvidenceError(
                "MODEL_INVALID_OUTPUT",
                str(exc),
                details={"attempts": attempts},
            ) from None
        except ProviderUnavailable as exc:
            if isinstance(exc, ProviderConnectionError) and attempts < max_attempts:
                sleep(0.5)
                continue
            raise PolicyEvidenceError(
                "MODEL_UNAVAILABLE",
                str(exc),
                details={"attempts": attempts},
            ) from None

        if on_output is not None:
            on_output(raw)
        try:
            parsed = parse_strict_json(raw) if isinstance(raw, (str, bytes)) else raw
            if not isinstance(parsed, dict):
                raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", "模型响应顶层必须是 JSON 对象")
        except PolicyEvidenceError as exc:
            raise PolicyEvidenceError(
                exc.code, exc.message, details={**exc.details, "attempts": attempts},
            ) from None

        elapsed_ms = round((monotonic() - started_all) * 1000, 1)
        return parsed, {
            "attempts": attempts,
            "elapsed_ms": elapsed_ms,
            "input_chars": serialized_len,
        }

    if last_timeout:
        raise PolicyEvidenceError(
            "MODEL_TIMEOUT",
            f"模型调用超时（共尝试 {attempts} 次）",
            details={"attempts": attempts},
        )
    raise PolicyEvidenceError(
        "MODEL_UNAVAILABLE",
        f"模型调用在 {attempts} 次尝试后仍不可用",
        details={"attempts": attempts},
    )
