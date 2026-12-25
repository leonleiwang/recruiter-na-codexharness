"""OpenAI-compatible Function Calling client for the Recruiter-Na Agent."""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

import requests

DEFAULT_AGENT_MODEL = "deepseek-v4.1-flash-1017"
DEFAULT_AGENT_FALLBACK_MODELS: tuple[str, ...] = ("qwen3.8-flash",)


def _split_models(raw: str) -> list[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


class AgentLLMError(RuntimeError):
    """Raised when the Agent LLM call fails unrecoverably."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    parse_error: str | None = None


@dataclass
class AgentModelResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_message: dict[str, Any] = field(default_factory=dict)


def _normalize_chat_completions_url(base_url: str) -> str:
    url = str(base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/responses"):
        url = url[: -len("/responses")]
    if url.endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def _parse_tool_call(raw: dict[str, Any], index: int) -> ToolCall:
    call_id = str(raw.get("id") or f"call_{index}")
    fn = raw.get("function") or {}
    name = str(fn.get("name") or "").strip()
    raw_args = fn.get("arguments")
    if isinstance(raw_args, dict):
        return ToolCall(id=call_id, name=name, arguments=raw_args, raw_arguments=json.dumps(raw_args, ensure_ascii=False))
    raw_str = str(raw_args if raw_args is not None else "{}").strip() or "{}"
    try:
        parsed = json.loads(raw_str)
    except json.JSONDecodeError as exc:
        return ToolCall(
            id=call_id,
            name=name,
            arguments={},
            raw_arguments=raw_str,
            parse_error=f"INVALID_TOOL_ARGUMENTS_JSON: {exc}",
        )
    if not isinstance(parsed, dict):
        return ToolCall(
            id=call_id,
            name=name,
            arguments={},
            raw_arguments=raw_str,
            parse_error="INVALID_TOOL_ARGUMENTS_TYPE: expected JSON object",
        )
    return ToolCall(id=call_id, name=name, arguments=parsed, raw_arguments=raw_str)


@dataclass
class AgentLLMClient:
    """Thin HTTP client speaking OpenAI ``/chat/completions`` with ``tools``."""

    endpoint_url: str
    model: str
    api_key: str
    timeout_seconds: float = 45.0
    temperature: float = 0.2
    fallback_models: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> AgentLLMClient:
        raw_url = (
            os.environ.get("RECRUITER_AGENT_BASE_URL")
            or os.environ.get("MATCH_BAILIAN_BASE_URL")
            or os.environ.get("RECRUITER_LLM_BASE_URL")
            or ""
        ).strip()
        endpoint = _normalize_chat_completions_url(raw_url)
        key_env = (os.environ.get("RECRUITER_LLM_API_KEY_ENV") or "").strip()
        api_key = (
            os.environ.get("RECRUITER_AGENT_API_KEY")
            or os.environ.get("DASHSCOPE_API_KEY")
            or os.environ.get("RECRUITER_LLM_API_KEY")
            or (os.environ.get(key_env) if key_env else "")
            or ""
        ).strip()
        model = (
            os.environ.get("RECRUITER_AGENT_MODEL")
            or os.environ.get("RECRUITER_LLM_MODEL")
            or DEFAULT_AGENT_MODEL
        ).strip()
        raw_fallbacks = (
            os.environ.get("RECRUITER_AGENT_FALLBACK_MODELS")
            or os.environ.get("RECRUITER_DECISION_FALLBACK_MODELS")
            or ""
        )
        fb_candidates = _split_models(raw_fallbacks) or list(DEFAULT_AGENT_FALLBACK_MODELS)
        dedup_fallbacks: list[str] = []
        for name in fb_candidates:
            if name and name != model and name not in dedup_fallbacks:
                dedup_fallbacks.append(name)
        try:
            timeout = max(5.0, float(os.environ.get("RECRUITER_AGENT_TIMEOUT_SECONDS", "45")))
        except (TypeError, ValueError):
            timeout = 45.0
        return cls(
            endpoint_url=endpoint,
            model=model,
            api_key=api_key,
            timeout_seconds=timeout,
            fallback_models=tuple(dedup_fallbacks),
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AgentModelResponse:
        if not self.endpoint_url or not self.model or not self.api_key:
            raise AgentLLMError("AGENT_LLM_CONFIG_MISSING")

        ordered_models: list[str] = []
        for name in [self.model, *self.fallback_models]:
            if name and name not in ordered_models:
                ordered_models.append(name)

        last_error: Exception | None = None
        for idx, model_name in enumerate(ordered_models):
            try:
                return self._chat_once(model_name, messages, tools)
            except Exception as exc:
                last_error = exc
                if idx + 1 < len(ordered_models):
                    print(
                        f"[agent-llm-fallback] failed_model={model_name} next_model={ordered_models[idx + 1]} err={exc}",
                        file=sys.stderr,
                        flush=True,
                    )
        raise last_error or AgentLLMError("AGENT_LLM_UNKNOWN_FAILURE")

    def _chat_once(
        self,
        model_name: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AgentModelResponse:
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": self.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        backoffs = (0.5, 1.5)
        last_error: Exception | None = None
        for attempt in range(len(backoffs) + 1):
            try:
                resp = requests.post(
                    self.endpoint_url,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout_seconds,
                    allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = AgentLLMError(f"AGENT_LLM_NETWORK_ERROR:{type(exc).__name__}")
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise last_error from exc
            except requests.RequestException as exc:
                raise AgentLLMError(f"AGENT_LLM_REQUEST_ERROR:{type(exc).__name__}") from exc

            if resp.status_code in {429, 500, 502, 503, 504}:
                last_error = AgentLLMError(f"AGENT_LLM_HTTP_{resp.status_code}")
                if attempt < len(backoffs):
                    time.sleep(backoffs[attempt])
                    continue
                raise last_error
            if resp.status_code >= 400:
                raise AgentLLMError(f"AGENT_LLM_HTTP_{resp.status_code}")

            try:
                data = resp.json()
            except ValueError as exc:
                raise AgentLLMError("AGENT_LLM_INVALID_JSON") from exc

            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                raise AgentLLMError("AGENT_LLM_EMPTY_CHOICES")
            msg = choices[0].get("message") or {}
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                content = "".join(
                    str(part.get("text") or "") for part in raw_content if isinstance(part, dict)
                ).strip()
            else:
                content = str(raw_content or "").strip()
            raw_calls = msg.get("tool_calls") or []
            tool_calls = [
                _parse_tool_call(call, idx)
                for idx, call in enumerate(raw_calls, 1)
                if isinstance(call, dict)
            ]
            raw_message: dict[str, Any] = {"role": "assistant", "content": content or None}
            if raw_calls:
                raw_message["tool_calls"] = raw_calls
            return AgentModelResponse(content=content, tool_calls=tool_calls, raw_message=raw_message)

        raise last_error or AgentLLMError("AGENT_LLM_UNKNOWN_FAILURE")
