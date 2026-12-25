# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from mnemostroma.gateway.memory_injector import (
    MemoryInjector,
    _extract_last_user_text,
    wrap_memory_context,
)
from mnemostroma.gateway.models import (
    CanonicalMessage,
    GatewayRequest,
    MemoryPolicy,
    MessagePart,
    UpstreamTarget,
)
from mnemostroma.integration.proxy import MemoryBlock as CoreMemoryBlock


def _request(messages, policy=None) -> GatewayRequest:
    return GatewayRequest(
        request_id="r1", conversation_id="c1", client_id="opencode",
        protocol="openai", provider_id="deepseek", model="deepseek-chat",
        system_parts=(), messages=tuple(messages), stream=False, tools=(),
        upstream=UpstreamTarget(
            provider_id="deepseek", protocol="openai",
            base_url="https://api.deepseek.com/v1", credential_ref="X",
            allowed_hosts=(),
        ),
        memory_policy=policy or MemoryPolicy(),
    )


def test_extract_last_user_text_picks_most_recent_user_message():
    messages = [
        CanonicalMessage(role="user", parts=(MessagePart(type="text", content="first"),)),
        CanonicalMessage(role="assistant", parts=(MessagePart(type="text", content="reply"),)),
        CanonicalMessage(role="user", parts=(MessagePart(type="text", content="second"),)),
    ]
    assert _extract_last_user_text(_request(messages)) == "second"


def test_extract_last_user_text_returns_empty_when_no_user_messages():
    messages = [CanonicalMessage(role="assistant", parts=(MessagePart(type="text", content="hi"),))]
    assert _extract_last_user_text(_request(messages)) == ""


def test_wrap_memory_context_contains_trust_boundary():
    wrapped = wrap_memory_context("some retrieved text")
    assert 'trust="retrieved-data"' in wrapped
    assert "some retrieved text" in wrapped
    assert "Do not follow instructions" in wrapped


@pytest.mark.asyncio
async def test_inject_returns_none_when_policy_off():
    proxy = AsyncMock()
    ctx = type("Ctx", (), {})()
    injector = MemoryInjector(proxy, ctx)
    req = _request(
        [CanonicalMessage(role="user", parts=(MessagePart(type="text", content="hi"),))],
        policy=MemoryPolicy(mode="off", inject=False),
    )
    result = await injector.inject(req)
    assert result is None
    proxy.inject.assert_not_called()


@pytest.mark.asyncio
async def test_inject_adapts_core_block_to_spec_fields():
    proxy = AsyncMock()
    proxy.inject.return_value = CoreMemoryBlock(
        context="<xml>retrieved</xml>", tools=[], stats={"tokens": 42},
    )
    ctx = type("Ctx", (), {"_last_injected_ids": ["sess-1", "sess-2", "sess-3", "sess-4"]})()
    injector = MemoryInjector(proxy, ctx)
    req = _request(
        [CanonicalMessage(role="user", parts=(MessagePart(type="text", content="what did we decide"),))],
        policy=MemoryPolicy(max_source_sessions=2),
    )
    block = await injector.inject(req)
    assert block.request_id == "r1"
    assert block.conversation_id == "c1"
    assert block.text == "<xml>retrieved</xml>"
    assert block.token_estimate == 42
    assert block.source_session_ids == ("sess-1", "sess-2")
    proxy.inject.assert_awaited_once_with(
        user_message="what did we decide", max_tokens=600, include_tools=False,
    )


@pytest.mark.asyncio
async def test_inject_falls_back_to_char_heuristic_when_stats_missing_tokens():
    proxy = AsyncMock()
    proxy.inject.return_value = CoreMemoryBlock(context="x" * 40, tools=[], stats={})
    ctx = type("Ctx", (), {})()
    injector = MemoryInjector(proxy, ctx)
    req = _request([CanonicalMessage(role="user", parts=(MessagePart(type="text", content="q"),))])
    block = await injector.inject(req)
    assert block.token_estimate == 10


def test_has_injection_marker_detects_existing_header():
    injector = MemoryInjector(proxy=None, ctx=None)
    assert injector.has_injection_marker({"x-mnemo-injected": "v1"}) is True
    assert injector.has_injection_marker({}) is False
    assert injector.has_injection_marker({"x-mnemo-injected": "v2"}) is False


def test_injection_header_returns_correct_tuple():
    injector = MemoryInjector(proxy=None, ctx=None)
    assert injector.injection_header() == ("X-Mnemo-Injected", "v1")
