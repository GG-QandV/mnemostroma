"""Shutdown and prompt injection must run in the logging-free build."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mnemostroma.conductor import Conductor
from mnemostroma.integration.proxy import ConductorProxy


@pytest.mark.asyncio
async def test_stop_with_log_writer_does_not_raise():
    conductor = Conductor()
    ctx = MagicMock()
    ctx.ram_index = {}
    ctx.step_logs = {}
    ctx.log_writer.stop = AsyncMock()
    ctx.persistence = ctx.dissolver = ctx.consolidation = ctx.db = None
    conductor.ctx = ctx

    await conductor.stop()

    ctx.log_writer.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_inject_with_subconscious_signals_does_not_raise():
    ctx = MagicMock()
    ctx.ram_index = {}
    ctx.experience_index = None
    ctx.config.integration.pure_context = True
    ctx.subconscious_signals = [{"signal": "caution", "tag": "db", "score": 0.5}]
    proxy = ConductorProxy(ctx)
    proxy._build_static_cache = lambda: "<static/>"

    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        block = await proxy.inject("hello")

    assert '<signal type="caution"' in block.context
