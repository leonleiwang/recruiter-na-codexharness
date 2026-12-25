"""LLM environment bridge for Policy Evidence (Bailian / OpenAI-compatible)."""
from __future__ import annotations

import json
import os
import sys
from typing import Any
from urllib.parse import urlsplit

import requests

from match.llm.bailian import BailianStructuredModel, BailianTransport
from match.policy_evidence.contracts import PolicyEvidenceError

DEFAULT_PRIMARY_LLM_MODEL = "deepseek-v4.1-flash-1017"
DEFAULT_FALLBACK_LLM_MODELS: tuple[str, ...] = ("qwen3.8-flash",)


def _split_models(raw: str) -> list[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int((os.environ.get(name) or str(default)).strip()))
    except (TypeError, ValueError):
        return default


def _is_bailian_workspace_url(base_url: str) -> bool:
    endpoint = urlsplit(base_url.rstrip("/"))
    return (
        endpoint.scheme == "https"
        and bool(endpoint.hostname)
        and endpoint.hostname.endswith(".maas.aliyuncs.com")
        and endpoint.netloc == endpoint.hostname
        and endpoint.path == "/compatible-mode/v1"
        and not endpoint.query
        and not endpoint.fragment
    )


class _OpenAICompatTransport:
    """Fallback OpenAI-compatible POST transport when base_url is non-Bailian."""

    def __init__(self, base_url: str, *, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key

    def post(self, path: str, body: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        url = self.base_url + (path if path.startswith("/") else f"/{path}")
        if not url.endswith("/chat/completions") and "/chat/completions" not in url:
            url = f"{self.base_url}/chat/completions"
        try:
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
                timeout=timeout_seconds,
                allow_redirects=False,
            )
            if resp.status_code >= 400:
                raise PolicyEvidenceError("PROVIDER_ERROR", f"LLM HTTP {resp.status_code}: {resp.text[:300]}")
            return json.loads(resp.text)
        except PolicyEvidenceError:
            raise
        except Exception as exc:
            raise PolicyEvidenceError("PROVIDER_ERROR", f"LLM 请求失败: {exc}") from exc


class FallbackStructuredModel:
    """Try primary and fallback Bailian/OpenAI-compatible models in order."""

    uses_network = True
    provider_id = "bailian"
    model_version: str | None = None

    def __init__(self, models: list[BailianStructuredModel]) -> None:
        if not models:
            raise ValueError("FallbackStructuredModel requires at least one model")
        self._models = models
        self.model_id = models[0].model_id
        self.max_requests_per_generate = len(models)

    @property
    def response_format_mode(self) -> str:
        return self._models[0].response_format_mode

    @property
    def calls(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in self._models:
            out.extend(m.calls)
        return out

    def generate(self, task: str, payload: dict[str, Any], schema: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        last_exc: Exception | None = None
        for idx, model in enumerate(self._models):
            try:
                result = model.generate(task, payload, schema, timeout_seconds=timeout_seconds)
                self.model_id = model.model_id
                return result
            except Exception as exc:
                last_exc = exc
                if idx + 1 < len(self._models):
                    next_model = self._models[idx + 1].model_id
                    print(
                        f"[llm-fallback] failed_model={model.model_id} next_model={next_model} err={type(exc).__name__}",
                        file=sys.stderr,
                        flush=True,
                    )
        assert last_exc is not None
        raise last_exc

    @classmethod
    def from_env(cls) -> FallbackStructuredModel:
        base_url = (
            os.environ.get("MATCH_BAILIAN_BASE_URL")
            or os.environ.get("RECRUITER_LLM_BASE_URL")
            or ""
        ).strip()
        if not base_url:
            raise PolicyEvidenceError("AUTH_REQUIRED", "未配置 MATCH_BAILIAN_BASE_URL 或 RECRUITER_LLM_BASE_URL")

        key_env = (os.environ.get("RECRUITER_LLM_API_KEY_ENV") or "").strip()
        api_key = (
            os.environ.get("DASHSCOPE_API_KEY")
            or (os.environ.get(key_env) if key_env else "")
            or os.environ.get("DEEPSEEK_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise PolicyEvidenceError("AUTH_REQUIRED", "未配置 DASHSCOPE_API_KEY 或 LLM API Key")

        primary = (
            os.environ.get("RECRUITER_DECISION_MODEL")
            or os.environ.get("RECRUITER_LLM_MODEL")
            or DEFAULT_PRIMARY_LLM_MODEL
        ).strip()
        raw_fallbacks = _split_models(os.environ.get("RECRUITER_DECISION_FALLBACK_MODELS") or "")
        fallbacks = raw_fallbacks if raw_fallbacks else list(DEFAULT_FALLBACK_LLM_MODELS)
        max_models = _env_int("RECRUITER_DECISION_MAX_MODELS", 2)
        ordered: list[str] = []
        for name in [primary, *fallbacks]:
            if name and name not in ordered:
                ordered.append(name)
        model_names = ordered[:max_models]

        if _is_bailian_workspace_url(base_url):
            transport: Any = BailianTransport(base_url, api_key=api_key)
        else:
            transport = _OpenAICompatTransport(base_url, api_key=api_key)

        models = [
            BailianStructuredModel(transport.post, model_id=name, retries=0, temperature=0.0)
            for name in model_names
        ]
        return cls(models)
