# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from mnemostroma.gateway.models import GatewayRequest, MemoryPolicy, UpstreamTarget
from mnemostroma.gateway.observer_bridge import ObserverBridge


def make_request(project_id="proj-a"):
    return GatewayRequest(
        request_id="req1", conversation_id="conv1", client_id="cli1",
        project_id=project_id, protocol="openai", provider_id="deepseek",
        model="deepseek-chat", system_parts=(), messages=(),
        stream=False, tools=(),
        upstream=UpstreamTarget(
            provider_id="deepseek", protocol="openai",
            base_url="https://api.deepseek.com/v1", credential_ref="X", allowed_hosts=(),
        ),
        memory_policy=MemoryPolicy(observe_user=True),
    )


@pytest.mark.asyncio
async def test_record_user_received_awaits_enqueue():
    outbox = MagicMock()
    outbox.enqueue = AsyncMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_user_received(make_request(), "hello")
    outbox.enqueue.assert_awaited_once()
    event = outbox.enqueue.call_args[0][0]
    assert event.project_id == "proj-a"


@pytest.mark.asyncio
async def test_record_assistant_finalized_awaits_enqueue():
    outbox = MagicMock()
    outbox.enqueue = AsyncMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_assistant_finalized(
        make_request(project_id="proj-b"), "response text", status="complete"
    )
    outbox.enqueue.assert_awaited_once()
    event = outbox.enqueue.call_args[0][0]
    assert event.project_id == "proj-b"


@pytest.mark.asyncio
async def test_missing_project_id_defaults_none():
    outbox = MagicMock()
    outbox.enqueue = AsyncMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_user_received(make_request(project_id=None), "hi")
    event = outbox.enqueue.call_args[0][0]
    assert event.project_id is None
