"""模型注入接口、结构化调用边界及离线实现。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Protocol


class ProviderUnavailable(RuntimeError):
    """Provider 当前无法执行请求。"""


class ProviderConnectionError(ProviderUnavailable):
    """连接失败，可在调用预算内对同一模型重试。"""


class ProviderInvalidOutput(ProviderUnavailable):
    """模型响应未通过格式检查。"""

    def __init__(self, message: str = "", *, raw_output: str | None = None) -> None:
        super().__init__(message)
        self.raw_output = raw_output


class ProviderHTTPError(ProviderUnavailable):
    """由 transport 提供 HTTP 状态，不传递响应正文。"""

    def __init__(self, status_code: int) -> None:
        super().__init__("模型请求返回 HTTP 错误")
        self.status_code = status_code


class StructuredModel(Protocol):
    uses_network: bool

    def generate(
        self, task: str, payload: dict, schema: dict, *, timeout_seconds: float,
    ) -> Any:
        """在指定时限内返回 JSON 对象或文本，超时时抛出 TimeoutError。"""
        ...


def provider_calls(model: object) -> list[dict]:
    """返回注入模型逐次记录的真实请求用量与耗时，离线替身返回空列表。"""
    calls = getattr(model, "calls", None)
    if not isinstance(calls, list):
        return []
    return [dict(record) for record in calls if isinstance(record, dict)]


class FixedStructuredModel:
    uses_network = False
    model_id = "mock-fixed"
    model_version = "1"

    def __init__(self, response: Any) -> None:
        self._response = deepcopy(response)

    def generate(self, task: str, payload: dict, schema: dict, *, timeout_seconds: float) -> Any:
        return deepcopy(self._response)


__all__ = [
    "FixedStructuredModel",
    "ProviderConnectionError",
    "ProviderHTTPError",
    "ProviderInvalidOutput",
    "ProviderUnavailable",
    "StructuredModel",
    "provider_calls",
]
