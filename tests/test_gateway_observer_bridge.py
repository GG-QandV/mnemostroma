# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mnemostroma.gateway.models import GatewayRequest, MemoryPolicy, UpstreamTarget
from mnemostroma.gateway.observer_bridge import ObserverBridge


def _request(policy=None) -> GatewayRequest:
    return GatewayRequest(
        request_id="r1", conversation_id="c1", client_id="opencode",
        protocol="openai", provider_id="deepseek", model="deepseek-chat",
        system_parts=(), messages=(), stream=False, tools=(),
        upstream=UpstreamTarget(
            provider_id="deepseek", protocol="openai",
            base_url="https://api.deepseek.com/v1", credential_ref="X", allowed_hosts=(),
        ),
        memory_policy=policy or MemoryPolicy(),
    )


@pytest.mark.asyncio
async def test_record_user_received_enqueues_event():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_user_received(_request(), "hello")
    outbox.enqueue.assert_called_once()
    event = outbox.enqueue.call_args[0][0]
    assert event.role == "user"
    assert event.status == "complete"
    assert event.dedupe_key == "r1:user"


@pytest.mark.asyncio
async def test_record_user_received_skipped_when_policy_disabled():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_user_received(_request(MemoryPolicy(observe_user=False)), "hello")
    outbox.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_record_assistant_finalized_enqueues_on_complete():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_assistant_finalized(_request(), "response text", status="complete")
    outbox.enqueue.assert_called_once()
    event = outbox.enqueue.call_args[0][0]
    assert event.status == "complete"
    assert event.dedupe_key == "r1:assistant"


@pytest.mark.asyncio
async def test_record_assistant_finalized_skipped_on_failed():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_assistant_finalized(_request(), "partial garbage", status="failed")
    outbox.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_record_assistant_finalized_partial_respects_allow_partial_capture():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    policy = MemoryPolicy(allow_partial_capture=False)
    await bridge.record_assistant_finalized(_request(policy), "cut off", status="partial")
    outbox.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_record_assistant_finalized_partial_allowed_when_policy_permits():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    policy = MemoryPolicy(allow_partial_capture=True)
    await bridge.record_assistant_finalized(_request(policy), "cut off", status="partial")
    outbox.enqueue.assert_called_once()


@pytest.mark.asyncio
async def test_record_assistant_finalized_skipped_when_policy_disabled():
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    policy = MemoryPolicy(observe_assistant=False)
    await bridge.record_assistant_finalized(_request(policy), "text", status="complete")
    outbox.enqueue.assert_not_called()


@pytest.mark.asyncio
async def test_record_user_received_survives_outbox_exception():
    outbox = MagicMock()
    outbox.enqueue.side_effect = RuntimeError("db locked")
    bridge = ObserverBridge(outbox)
    await bridge.record_user_received(_request(), "hello")
