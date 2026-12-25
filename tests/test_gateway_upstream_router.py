# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from mnemostroma.gateway.models import (
    CanonicalMessage,
    GatewayRequest,
    MemoryPolicy,
    MessagePart,
    UpstreamTarget,
)
from mnemostroma.gateway.errors import GatewayConfigError
from mnemostroma.gateway.upstream_router import (
    UpstreamDispatchError,
    UpstreamRouter,
    _messages_to_openai_payload,
    _resolve_credential,
)


def _upstream(**kwargs) -> UpstreamTarget:
    defaults = dict(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_ref="TEST_KEY",
        allowed_hosts=("api.deepseek.com",),
    )
    defaults.update(kwargs)
    return UpstreamTarget(**defaults)


def _request(upstream=None) -> GatewayRequest:
    return GatewayRequest(
        request_id="r1", conversation_id="c1", client_id="opencode",
        protocol="openai", provider_id="deepseek", model="deepseek-chat",
        system_parts=(), messages=(), stream=False, tools=(),
        upstream=upstream or _upstream(), memory_policy=MemoryPolicy(),
    )


def test_messages_to_openai_payload_joins_text_parts():
    messages = (CanonicalMessage(role="user", parts=(
        MessagePart(type="text", content="hello "),
        MessagePart(type="text", content="world"),
    )),)
    result = _messages_to_openai_payload(messages)
    assert result == [{"role": "user", "content": "hello world"}]


@pytest.mark.asyncio
async def test_validate_host_rejects_mismatched_upstream_host():
    router = UpstreamRouter()
    bad_upstream = _upstream(
        base_url="https://evil.example.com/v1",
        allowed_hosts=("api.deepseek.com",),
    )
    with pytest.raises(UpstreamDispatchError):
        router._validate_host(bad_upstream)
    await router.aclose()


def test_resolve_credential_raises_when_env_missing():
    with pytest.raises(GatewayConfigError):
        _resolve_credential("NONEXISTENT_ENV_VAR_XYZ")


@pytest.mark.asyncio
async def test_dispatch_json_raises_on_4xx(monkeypatch):
    router = UpstreamRouter()
    monkeypatch.setenv("TEST_KEY", "dummy-token")

    mock_response = MagicMock(status_code=401)
    router._client.post = AsyncMock(return_value=mock_response)

    with pytest.raises(UpstreamDispatchError):
        await router.dispatch_json(_request(), None)
    await router.aclose()


@pytest.mark.asyncio
async def test_dispatch_json_success(monkeypatch):
    router = UpstreamRouter()
    monkeypatch.setenv("TEST_KEY", "dummy-token")

    mock_response = MagicMock(status_code=200)
    mock_response.json.return_value = {"choices": [{"message": {"content": "hi"}}]}
    router._client.post = AsyncMock(return_value=mock_response)

    result = await router.dispatch_json(_request(), None)
    assert result["choices"][0]["message"]["content"] == "hi"
    await router.aclose()


@pytest.mark.asyncio
async def test_dispatch_json_timeout_raises_504(monkeypatch):
    import httpx
    router = UpstreamRouter()
    monkeypatch.setenv("TEST_KEY", "dummy-token")
    router._client.post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))

    with pytest.raises(UpstreamDispatchError) as exc_info:
        await router.dispatch_json(_request(), None)
    assert exc_info.value.status_code == 504
    await router.aclose()
