"""Unit tests for `app.agents.llm` — provider registry & `get_chat_model`.

These tests mock both `SettingsService` and the LangChain chat-model
constructors so they run without a database, network, or real API key.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm as llm_module
from app.agents.llm import (
    DEFAULT_PROVIDER,
    LLM_PROVIDERS,
    PROVIDER_REGISTRY,
    get_chat_model,
)


class _StubChatModel:
    pass


def _patch_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    overrides: dict[str, Any] | None,
    keys: dict[str, str | None],
) -> MagicMock:
    """Patch `SettingsService` inside `app.agents.llm` so that:

    - `get_setting("model_overrides")` returns `{"overrides": overrides}` when
      `overrides` is not None, else `None`.
    - `get_provider_key(name)` returns `keys.get(name)`.
    """
    service = MagicMock()

    async def _get_setting(key: str) -> dict[str, Any] | None:
        if key == "model_overrides" and overrides is not None:
            return {"overrides": overrides}
        return None

    async def _get_provider_key(provider: str) -> str | None:
        return keys.get(provider)

    service.get_setting = AsyncMock(side_effect=_get_setting)
    service.get_provider_key = AsyncMock(side_effect=_get_provider_key)

    monkeypatch.setattr(llm_module, "SettingsService", lambda session: service)
    monkeypatch.setattr(
        llm_module,
        "get_settings",
        lambda: SimpleNamespace(
            aws_region="us-east-1",
            bedrock_api_key="",
            claude_model=PROVIDER_REGISTRY[DEFAULT_PROVIDER]["default_model"],
            llm_timeout_sec=300,
            llm_max_tokens=16000,
            bedrock_retry_max_attempts=5,
            bedrock_retry_initial_seconds=1,
            bedrock_retry_max_seconds=30,
        ),
    )
    return service


@pytest.mark.asyncio
async def test_get_chat_model_uses_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit `model_overrides[role]` entry wins over the registry default."""
    _patch_service(
        monkeypatch,
        overrides={"framing": {"provider": "anthropic", "model": "claude-3-5-haiku-latest"}},
        keys={"anthropic": "sk-test"},
    )
    model = _StubChatModel()
    constructor = MagicMock(return_value=model)
    monkeypatch.setattr(llm_module, "ChatAnthropic", constructor)

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("framing", session=session)

    assert result is model
    assert getattr(result, llm_module.PRODUCTION_MODEL_MARKER) is True
    constructor.assert_called_once_with(model="claude-3-5-haiku-latest", api_key="sk-test")


@pytest.mark.asyncio
async def test_get_chat_model_uses_default_when_no_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falls back to DEFAULT_PROVIDER + provider's default_model when no override.

    DEFAULT_PROVIDER is now ``"aws"`` which uses ChatBedrockConverse.
    We mock the factory so no real boto3 call is made.
    """
    _patch_service(
        monkeypatch,
        overrides=None,
        keys={"aws": None},  # aws requires_key=False, key value irrelevant
    )
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("BEDROCK_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_MODEL", PROVIDER_REGISTRY[DEFAULT_PROVIDER]["default_model"])
    model = _StubChatModel()
    constructor = MagicMock(return_value=model)
    monkeypatch.setattr(llm_module, "ChatBedrockConverse", constructor)

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("framing", session=session)

    assert result is model
    assert getattr(result, llm_module.PRODUCTION_MODEL_MARKER) is True
    # The factory passes model= and region_name= (at minimum).
    call_kwargs = constructor.call_args.kwargs
    assert call_kwargs.get("model") == PROVIDER_REGISTRY[DEFAULT_PROVIDER]["default_model"]


@pytest.mark.asyncio
async def test_get_chat_model_raises_when_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider requires a key but none is configured -> ValueError.

    Use an explicit anthropic override (requires_key=True) to exercise
    the missing-key guard — aws is now requires_key=False so it won't raise.
    """
    _patch_service(
        monkeypatch,
        overrides={"framing": {"provider": "anthropic", "model": "claude-3-5-haiku-latest"}},
        keys={"anthropic": None},
    )

    session = MagicMock(spec=AsyncSession)
    with pytest.raises(ValueError, match="No API key configured for provider 'anthropic'"):
        await get_chat_model("framing", session=session)


@pytest.mark.asyncio
async def test_get_chat_model_raises_on_unknown_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Override referencing an unknown provider -> ValueError."""
    _patch_service(
        monkeypatch,
        overrides={"framing": {"provider": "nonexistent", "model": "mystery"}},
        keys={},
    )

    session = MagicMock(spec=AsyncSession)
    with pytest.raises(ValueError, match="Unknown provider"):
        await get_chat_model("framing", session=session)


@pytest.mark.asyncio
async def test_get_chat_model_ollama_no_key_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama factory must succeed even with no stored API key."""
    _patch_service(
        monkeypatch,
        overrides={"framing": {"provider": "ollama", "model": "llama3.2"}},
        keys={"ollama": None},
    )
    model = _StubChatModel()
    constructor = MagicMock(return_value=model)
    monkeypatch.setattr(llm_module, "ChatOllama", constructor)

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("framing", session=session)

    assert result is model
    assert getattr(result, llm_module.PRODUCTION_MODEL_MARKER) is True
    constructor.assert_called_once()
    # Model must be forwarded; key argument is provider-specific (ollama ignores it).
    call_kwargs = constructor.call_args.kwargs
    assert call_kwargs.get("model") == "llama3.2"


@pytest.mark.asyncio
async def test_get_chat_model_aws_constructs_bedrock_converse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AWS Bedrock factory is now implemented via ChatBedrockConverse."""
    _patch_service(
        monkeypatch,
        overrides={
            "framing": {
                "provider": "aws",
                "model": "us.anthropic.claude-haiku-3-5-20241022-v1:0",
            }
        },
        keys={"aws": None},  # requires_key=False; env vars supply real creds
    )
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("BEDROCK_API_KEY", raising=False)
    model = _StubChatModel()
    constructor = MagicMock(return_value=model)
    monkeypatch.setattr(llm_module, "ChatBedrockConverse", constructor)

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("framing", session=session)

    assert result is model
    assert getattr(result, llm_module.PRODUCTION_MODEL_MARKER) is True
    # Factory must forward the model id.
    call_kwargs = constructor.call_args.kwargs
    assert call_kwargs.get("model") == "us.anthropic.claude-haiku-3-5-20241022-v1:0"


@pytest.mark.asyncio
async def test_get_chat_model_aws_resolves_bedrock_credentials_per_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each AWS call must resolve credential-bundle keys independently."""
    keys = {"aws": "AKIAFIRSTKEY1234567:secret-a"}
    _patch_service(
        monkeypatch,
        overrides={
            "framing": {
                "provider": "aws",
                "model": "us.anthropic.claude-haiku-3-5-20241022-v1:0",
            }
        },
        keys=keys,
    )
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("BEDROCK_API_KEY", raising=False)

    first_model = _StubChatModel()
    second_model = _StubChatModel()
    constructor = MagicMock(side_effect=[first_model, second_model])
    monkeypatch.setattr(llm_module, "ChatBedrockConverse", constructor)

    session = MagicMock(spec=AsyncSession)
    first_result = await get_chat_model("framing", session=session)
    keys["aws"] = "AKIASECONDKEY7654321:secret-b"
    second_result = await get_chat_model("framing", session=session)

    assert first_result is first_model
    assert second_result is second_model
    assert constructor.call_count == 2
    first_call = constructor.call_args_list[0].kwargs
    second_call = constructor.call_args_list[1].kwargs
    assert first_call["aws_access_key_id"].get_secret_value() == "AKIAFIRSTKEY1234567"
    assert first_call["aws_secret_access_key"].get_secret_value() == "secret-a"
    assert second_call["aws_access_key_id"].get_secret_value() == "AKIASECONDKEY7654321"
    assert second_call["aws_secret_access_key"].get_secret_value() == "secret-b"
    assert "AWS_ACCESS_KEY_ID" not in os.environ
    assert "AWS_SECRET_ACCESS_KEY" not in os.environ


@pytest.mark.asyncio
async def test_get_chat_model_aws_uses_bearer_bedrock_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-credential BEDROCK_API_KEY uses direct Bearer-token Bedrock HTTP."""
    _patch_service(
        monkeypatch,
        overrides={
            "framing": {
                "provider": "aws",
                "model": "us.anthropic.claude-haiku-3-5-20241022-v1:0",
            }
        },
        keys={"aws": "bedrock:api-key"},
    )
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-west-2")

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("framing", session=session)

    assert type(result).__name__ == "_BedrockBearerChatModel"
    assert result.model == "us.anthropic.claude-haiku-3-5-20241022-v1:0"
    assert result.region_name == "us-west-2"
    assert result.timeout_sec == 300
    assert result.max_tokens == 16000
    assert llm_module.provider_name_for(result) == "aws"


@pytest.mark.asyncio
async def test_get_chat_model_aws_prefers_configured_key_over_ambient_iam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured Bedrock keys must win over ambient AWS_ACCESS_KEY_ID env vars."""
    _patch_service(
        monkeypatch,
        overrides={
            "framing": {
                "provider": "aws",
                "model": "us.anthropic.claude-haiku-3-5-20241022-v1:0",
            }
        },
        keys={"aws": "AKIACONFIGUREDKEY123:configured-secret"},
    )
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAAMBIENTKEY999")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    monkeypatch.delenv("BEDROCK_API_KEY", raising=False)

    model = _StubChatModel()
    constructor = MagicMock(return_value=model)
    monkeypatch.setattr(llm_module, "ChatBedrockConverse", constructor)

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("framing", session=session)

    assert result is model
    call_kwargs = constructor.call_args.kwargs
    assert call_kwargs["aws_access_key_id"].get_secret_value() == "AKIACONFIGUREDKEY123"
    assert call_kwargs["aws_secret_access_key"].get_secret_value() == "configured-secret"


@pytest.mark.asyncio
async def test_get_chat_model_aws_bearer_uses_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bearer-token Bedrock calls use the app-level LLM timeout setting."""
    _patch_service(
        monkeypatch,
        overrides={
            "research": {
                "provider": "aws",
                "model": "us.anthropic.claude-haiku-3-5-20241022-v1:0",
            }
        },
        keys={"aws": "bedrock:api-key"},
    )
    monkeypatch.setattr(
        llm_module,
        "get_settings",
        lambda: SimpleNamespace(
            aws_region="us-east-1",
            bedrock_api_key="",
            claude_model=PROVIDER_REGISTRY[DEFAULT_PROVIDER]["default_model"],
            llm_timeout_sec=900,
            llm_max_tokens=24000,
            bedrock_retry_max_attempts=7,
            bedrock_retry_initial_seconds=2,
            bedrock_retry_max_seconds=45,
        ),
    )
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)

    session = MagicMock(spec=AsyncSession)
    result = await get_chat_model("research", session=session)

    assert type(result).__name__ == "_BedrockBearerChatModel"
    assert result.timeout_sec == 900
    assert result.max_tokens == 24000
    assert result.retry_max_attempts == 7


def _bedrock_response(status_code: int, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        status_code,
        json=payload,
        request=httpx.Request("POST", "https://bedrock-runtime.us-east-1.amazonaws.com/model/x/invoke"),
    )


def _bedrock_success(text: str = "ok") -> httpx.Response:
    return _bedrock_response(
        200,
        {
            "content": [{"type": "text", "text": text}],
            "usage": {},
            "stop_reason": "end_turn",
        },
    )


class _FakeSyncClient:
    calls = 0
    responses: list[httpx.Response] = []

    def __init__(self, *, timeout: int) -> None:
        self.timeout = timeout

    def __enter__(self) -> _FakeSyncClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def post(self, *_args: object, **_kwargs: object) -> httpx.Response:
        type(self).calls += 1
        return type(self).responses.pop(0)


class _FakeAsyncClient:
    calls = 0
    responses: list[httpx.Response] = []

    def __init__(self, *, timeout: int) -> None:
        self.timeout = timeout

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def post(self, *_args: object, **_kwargs: object) -> httpx.Response:
        type(self).calls += 1
        return type(self).responses.pop(0)


def _bearer_model(*, attempts: int = 3) -> Any:
    return llm_module._BedrockBearerChatModel(
        model="us.anthropic.claude-haiku-3-5-20241022-v1:0",
        api_key="bedrock:api-key",
        retry_max_attempts=attempts,
        retry_initial_seconds=0,
        retry_max_seconds=0,
    )


def test_bedrock_bearer_retries_transient_503_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeSyncClient.calls = 0
    _FakeSyncClient.responses = [
        _bedrock_response(
            503,
            {"message": "Too many connections, please wait before trying again."},
        ),
        _bedrock_success("ok after retry"),
    ]
    monkeypatch.setattr(llm_module.httpx, "Client", _FakeSyncClient)

    result = _bearer_model(attempts=2)._generate([HumanMessage(content="hello")])

    assert result.generations[0].message.content == "ok after retry"
    assert _FakeSyncClient.calls == 2


def test_bedrock_bearer_exhausts_transient_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeSyncClient.calls = 0
    _FakeSyncClient.responses = [
        _bedrock_response(429, {"message": "rate limited"}),
        _bedrock_response(503, {"message": "Too many connections"}),
    ]
    monkeypatch.setattr(llm_module.httpx, "Client", _FakeSyncClient)

    with pytest.raises(RuntimeError, match="after 2 attempts with HTTP 503"):
        _bearer_model(attempts=2)._generate([HumanMessage(content="hello")])
    assert _FakeSyncClient.calls == 2


def test_bedrock_bearer_does_not_retry_non_transient_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeSyncClient.calls = 0
    _FakeSyncClient.responses = [
        _bedrock_response(400, {"message": "bad request"}),
        _bedrock_success("should not be used"),
    ]
    monkeypatch.setattr(llm_module.httpx, "Client", _FakeSyncClient)

    with pytest.raises(RuntimeError, match="HTTP 400"):
        _bearer_model(attempts=2)._generate([HumanMessage(content="hello")])
    assert _FakeSyncClient.calls == 1


@pytest.mark.asyncio
async def test_bedrock_bearer_async_retries_transient_503_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeAsyncClient.calls = 0
    _FakeAsyncClient.responses = [
        _bedrock_response(503, {"message": "Too many connections"}),
        _bedrock_success("async ok"),
    ]
    monkeypatch.setattr(llm_module.httpx, "AsyncClient", _FakeAsyncClient)

    result = await _bearer_model(attempts=2)._agenerate([HumanMessage(content="hello")])

    assert result.generations[0].message.content == "async ok"
    assert _FakeAsyncClient.calls == 2


def test_provider_registry_has_all_llm_providers() -> None:
    """The registry must cover exactly the V1 LLM provider set."""
    assert set(PROVIDER_REGISTRY.keys()) == {"anthropic", "openai", "google", "aws", "ollama"}
    assert LLM_PROVIDERS == set(PROVIDER_REGISTRY.keys())
    assert DEFAULT_PROVIDER in LLM_PROVIDERS


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_role", ["", "   "])
async def test_get_chat_model_rejects_empty_role(bad_role: str) -> None:
    """An empty/whitespace role string must be rejected before any DB I/O."""
    session = MagicMock(spec=AsyncSession)
    with pytest.raises(ValueError, match="non-empty"):
        await get_chat_model(bad_role, session=session)
