"""Unit tests for unified LLM routing (primary: deepseek-v4.1-flash-1017, fallback: qwen3.8-flash)."""
from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock, patch

import pytest

if "pymysql" not in sys.modules:
    stub = types.ModuleType("pymysql")
    stub.cursors = types.SimpleNamespace(DictCursor=object)
    sys.modules["pymysql"] = stub

from rn.agent.llm_client import AgentLLMClient, AgentLLMError
from rn.resume_intake import cloud_adapter
from rn.resume_screening.decision.policy_model_bridge import (
    DEFAULT_FALLBACK_LLM_MODELS,
    DEFAULT_PRIMARY_LLM_MODEL,
    FallbackStructuredModel,
)


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "RECRUITER_DECISION_MODEL",
        "RECRUITER_DECISION_FALLBACK_MODELS",
        "RECRUITER_DECISION_MAX_MODELS",
        "RECRUITER_AGENT_MODEL",
        "RECRUITER_AGENT_FALLBACK_MODELS",
        "RECRUITER_LLM_MODEL",
        "RECRUITER_LLM_API_KEY",
        "RECRUITER_LLM_API_KEY_ENV",
        "RECRUITER_AGENT_API_KEY",
        "RECRUITER_AGENT_BASE_URL",
        "RECRUITER_LLM_BASE_URL",
        "DEEPSEEK_API_KEY",
        "RN_INTAKE_STRUCTURED_MODEL",
        "RN_INTAKE_STRUCTURED_FALLBACK_MODELS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_fallback_structured_model_defaults_and_failover(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("MATCH_BAILIAN_BASE_URL", "https://example.maas.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")

    fsm = FallbackStructuredModel.from_env()
    assert [m.model_id for m in fsm._models] == [
        DEFAULT_PRIMARY_LLM_MODEL,
        *DEFAULT_FALLBACK_LLM_MODELS,
    ]
    assert [m.model_id for m in fsm._models] == ["deepseek-v4.1-flash-1017", "qwen3.8-flash"]

    fsm._models[0].generate = MagicMock(side_effect=RuntimeError("primary timeout"))
    fsm._models[1].generate = MagicMock(return_value={"ok": True})

    out = fsm.generate("task", {"a": 1}, {"type": "object"}, timeout_seconds=5.0)
    assert out == {"ok": True}
    assert fsm.model_id == "qwen3.8-flash"
    err = capsys.readouterr().err
    assert "[llm-fallback]" in err
    assert "failed_model=deepseek-v4.1-flash-1017" in err
    assert "next_model=qwen3.8-flash" in err


def test_agent_llm_client_defaults_and_failover(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("MATCH_BAILIAN_BASE_URL", "https://example.maas.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")

    client = AgentLLMClient.from_env()
    assert client.model == "deepseek-v4.1-flash-1017"
    assert client.fallback_models == ("qwen3.8-flash",)

    called_models: list[str] = []

    def fake_chat_once(model_name: str, messages, tools=None):
        called_models.append(model_name)
        if model_name == "deepseek-v4.1-flash-1017":
            raise AgentLLMError("AGENT_LLM_HTTP_503")
        return {"model": model_name}

    with patch.object(client, "_chat_once", side_effect=fake_chat_once):
        res = client.chat([{"role": "user", "content": "hi"}])

    assert res == {"model": "qwen3.8-flash"}
    assert called_models == ["deepseek-v4.1-flash-1017", "qwen3.8-flash"]
    err = capsys.readouterr().err
    assert "[agent-llm-fallback]" in err
    assert "failed_model=deepseek-v4.1-flash-1017" in err
    assert "next_model=qwen3.8-flash" in err


def test_cloud_adapter_requires_model_and_wires_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_llm_env(monkeypatch)
    base_env = {
        "RN_INTAKE_CLOUD_ENABLED": "true",
        "MATCH_BAILIAN_BASE_URL": "https://example.maas.aliyuncs.com/compatible-mode/v1",
        "DASHSCOPE_API_KEY": "test-key",
        "RN_MINERU_API_TOKEN": "test-mineru-token",
    }

    with pytest.raises(ValueError, match="STRUCTURED_MODEL_REQUIRED"):
        cloud_adapter.factory(dict(base_env))

    env_with_model = {
        **base_env,
        "RN_INTAKE_STRUCTURED_MODEL": "deepseek-v4.1-flash-1017",
    }
    bundle = cloud_adapter.factory(env_with_model)
    model = bundle["model"]
    assert isinstance(model, FallbackStructuredModel)
    assert [m.model_id for m in model._models] == ["deepseek-v4.1-flash-1017", "qwen3.8-flash"]
