# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_conductor_passes_ctx_proxy_db_to_gateway_server():
    from mnemostroma.gateway.server import GatewayServer

    fake_config = MagicMock()
    fake_config.providers = {}
    fake_config.enabled = False
    fake_config.limits.max_context_tokens = 600
    fake_config.outbox.max_attempts = 12
    fake_config.outbox.batch_size = 25
    fake_config.outbox.retention_hours = 168

    ctx = MagicMock()
    proxy = MagicMock()
    db = MagicMock()

    server = GatewayServer(fake_config, ctx=ctx, proxy=proxy, db=db)
    assert server._ctx is ctx
    assert server._proxy is proxy
    assert server._db is db


@pytest.mark.asyncio
async def test_gateway_server_builds_app_only_in_start_not_init():
    from mnemostroma.gateway.server import GatewayServer

    config = MagicMock()
    config.providers = {}
    config.enabled = False
    config.limits.max_context_tokens = 600
    config.outbox.max_attempts = 12
    config.outbox.batch_size = 25
    config.outbox.retention_hours = 168

    server = GatewayServer(config, ctx=MagicMock(), proxy=MagicMock(), db=MagicMock())
    assert server._app is None
    assert server._outbox is None


@pytest.mark.asyncio
async def test_outbox_worker_awaits_fetch_ready_batch():
    from mnemostroma.gateway.server import GatewayServer

    config = MagicMock()
    config.providers = {}
    config.enabled = False
    config.limits.max_context_tokens = 600
    config.outbox.max_attempts = 12
    config.outbox.batch_size = 10
    config.outbox.retention_hours = 168

    server = GatewayServer(config, ctx=MagicMock(), proxy=MagicMock(), db=MagicMock())
    server._outbox = AsyncMock()
    server._outbox.fetch_ready_batch.return_value = []
    server._draining = False

    async def _stop_after_one():
        await server._outbox_worker_loop()

    import asyncio
    task = asyncio.create_task(_stop_after_one())
    await asyncio.sleep(0.1)
    server._draining = True
    await task

    server._outbox.fetch_ready_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_one_awaits_mark_delivered_on_success():
    from mnemostroma.gateway.server import GatewayServer

    config = MagicMock()
    config.providers = {}
    config.enabled = False
    config.limits.max_context_tokens = 600
    config.outbox.max_attempts = 12
    config.outbox.batch_size = 25
    config.outbox.retention_hours = 168

    server = GatewayServer(config, ctx=MagicMock(), proxy=MagicMock(), db=MagicMock())
    server._outbox = AsyncMock()

    row = {
        "payload_json": '{"text": "hi", "conversation_id": "c1", "role": "user"}',
        "event_id": "e1", "attempts": 0,
    }

    with patch("mnemostroma.observer.pipeline.observer_pipeline", new=AsyncMock()):
        await server._deliver_one(row)

    server._outbox.mark_delivered.assert_awaited_once_with("e1")
    server._outbox.mark_retry.assert_not_called()


@pytest.mark.asyncio
async def test_deliver_one_awaits_mark_retry_on_failure():
    from mnemostroma.gateway.server import GatewayServer

    config = MagicMock()
    config.providers = {}
    config.enabled = False
    config.limits.max_context_tokens = 600
    config.outbox.max_attempts = 12
    config.outbox.batch_size = 25
    config.outbox.retention_hours = 168

    server = GatewayServer(config, ctx=MagicMock(), proxy=MagicMock(), db=MagicMock())
    server._outbox = AsyncMock()

    row = {
        "payload_json": '{"text": "hi", "conversation_id": "c1", "role": "user"}',
        "event_id": "e1", "attempts": 2,
    }

    with patch(
        "mnemostroma.observer.pipeline.observer_pipeline",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await server._deliver_one(row)

    server._outbox.mark_retry.assert_awaited_once()
    call_args = server._outbox.mark_retry.call_args
    assert call_args[0][0] == "e1"
    assert "boom" in call_args[1]["error_code"]
