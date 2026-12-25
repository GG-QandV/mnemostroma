# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from mnemostroma.gateway.models import GatewayProfile, GatewayRequest, MemoryPolicy, UpstreamTarget
from mnemostroma.gateway.openai_facade import (
    OpenAICompatibleFacade,
    _extract_last_user_text_for_observe,
    _extract_response_text,
)
from mnemostroma.gateway.upstream_router import UpstreamDispatchError


def _facade(**overrides):
    profile = GatewayProfile(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_env="X",
        exposed_models=("deepseek-chat",), match_client_ids=("opencode",),
    )
    upstream = UpstreamTarget(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_ref="X", allowed_hosts=(),
    )
    memory_injector = AsyncMock()
    memory_injector.has_injection_marker.return_value = False
    memory_injector.inject = AsyncMock(return_value=None)
    memory_injector.injection_header = MagicMock(return_value=("X-Mnemo-Injected", "v1"))

    upstream_router = AsyncMock()
    observer_bridge = AsyncMock()

    outbox = MagicMock()
    outbox.record_audit = AsyncMock()

    kwargs = dict(
        provider_id="deepseek", profile=profile, upstream=upstream,
        memory_policy=MemoryPolicy(), memory_injector=memory_injector,
        upstream_router=upstream_router, observer_bridge=observer_bridge,
        outbox=outbox,
    )
    kwargs.update(overrides)
    return OpenAICompatibleFacade(**kwargs), observer_bridge, upstream_router


def _mock_http_request(body: dict, headers: dict | None = None):
    req = MagicMock()
    req.json = AsyncMock(return_value=body)
    req.headers = headers or {}
    return req


def test_extract_last_user_text_for_observe():
    req = MagicMock()
    req.messages = []
    assert _extract_last_user_text_for_observe(req) == ""


def test_extract_response_text_handles_missing_fields():
    assert _extract_response_text({}) == ""
    assert _extract_response_text({"choices": []}) == ""
    assert _extract_response_text(
        {"choices": [{"message": {"content": "hi"}}]}
    ) == "hi"


@pytest.mark.asyncio
async def test_non_stream_records_user_received_before_upstream():
    facade, observer, router = _facade()
    router.dispatch_json.return_value = {"choices": [{"message": {"content": "reply"}}]}
    http_req = _mock_http_request({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": "hello"}],
    })
    await facade.handle_chat_completions(http_req, upstream_model="deepseek-chat")

    observer.record_user_received.assert_called_once()
    args = observer.record_user_received.call_args[0]
    assert args[1] == "hello"


@pytest.mark.asyncio
async def test_non_stream_records_assistant_finalized_complete():
    facade, observer, router = _facade()
    router.dispatch_json.return_value = {"choices": [{"message": {"content": "reply text"}}]}
    http_req = _mock_http_request({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": "hello"}],
    })
    await facade.handle_chat_completions(http_req, upstream_model="deepseek-chat")

    observer.record_assistant_finalized.assert_called_once()
    call_args = observer.record_assistant_finalized.call_args
    assert call_args[0][1] == "reply text"
    assert call_args[1]["status"] == "complete"


@pytest.mark.asyncio
async def test_non_stream_upstream_failure_skips_assistant_event():
    facade, observer, router = _facade()
    router.dispatch_json.side_effect = UpstreamDispatchError("boom", status_code=502)
    http_req = _mock_http_request({
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": "hello"}],
    })

    with pytest.raises(HTTPException):
        await facade.handle_chat_completions(http_req, upstream_model="deepseek-chat")

    observer.record_user_received.assert_called_once()
    observer.record_assistant_finalized.assert_not_called()


def test_extract_sse_text_fragment_parses_delta_content():
    chunk = b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
    fragment = OpenAICompatibleFacade._extract_sse_text_fragment(chunk)
    assert fragment == "hel"


def test_extract_sse_text_fragment_skips_done_marker():
    chunk = b"data: [DONE]\n\n"
    fragment = OpenAICompatibleFacade._extract_sse_text_fragment(chunk)
    assert fragment == ""


def test_extract_sse_text_fragment_ignores_malformed_json():
    chunk = b"data: not valid json\n\n"
    fragment = OpenAICompatibleFacade._extract_sse_text_fragment(chunk)
    assert fragment == ""
