"""The probes ask the daemon whether it is alive; no tool takes part in the answer."""
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from mnemostroma.conductor import Conductor
from mnemostroma.integration import (
    http_proxy,
    http_read_adapter,
    mcp_http_adapter,
    mcp_oauth_adapter,
    mcp_sse_adapter,
    mcp_stdio_adapter,
)
from mnemostroma.integration.proxy import ConductorProxy

LOCAL = "http://127.0.0.1"


@pytest.fixture
def daemon(monkeypatch):
    """A living daemon in which every tool is broken."""
    monkeypatch.setattr("mnemostroma.tools.read.ctx_active", AsyncMock(side_effect=RuntimeError("tool is broken")))
    conductor = Conductor()
    conductor.ctx = MagicMock(ram_index={"a": 1, "b": 2})
    return conductor


@pytest.mark.parametrize("module, make", [
    (mcp_http_adapter, mcp_http_adapter.make_observe_app),
    (http_read_adapter, http_read_adapter.make_http_read_app),
    (mcp_sse_adapter, lambda: mcp_sse_adapter.make_mcp_app(None)),
    (mcp_sse_adapter, lambda: mcp_sse_adapter.make_observe_app(None)),
], ids=["http", "http-read", "sse-mcp", "sse-observe"])
def test_health_over_ipc(module, make, daemon, monkeypatch):
    monkeypatch.setattr(module, "safe_ipc_call", daemon.dispatch)
    reply = TestClient(make(), base_url=LOCAL).get("/health")
    assert (reply.status_code, reply.json()["status"], reply.json()["daemon"]) == (200, "ok", "connected")


@pytest.mark.parametrize("make", [mcp_sse_adapter.make_mcp_app, mcp_sse_adapter.make_observe_app])
def test_health_inside_the_daemon(make, daemon):
    reply = TestClient(make(daemon), base_url=LOCAL).get("/health")
    assert (reply.status_code, reply.json()["status"]) == (200, "ok")


def test_health_of_the_proxy(daemon, monkeypatch):
    monkeypatch.setattr(http_proxy, "_door", None)
    monkeypatch.setattr(http_proxy, "_pool", SimpleNamespace(call=daemon.dispatch))
    client = TestClient(Starlette(routes=[Route("/health", http_proxy.health)]))
    assert client.get("/health").json() == {"status": "ok", "mcpConfirmed": True}


async def test_mcp_config_probe(daemon, monkeypatch):
    monkeypatch.setattr(mcp_oauth_adapter, "safe_ipc_call", daemon.dispatch)
    assert await mcp_oauth_adapter._probe_daemon_status() == "ok"


async def test_a_daemon_that_has_not_started_is_not_alive(monkeypatch):
    monkeypatch.setattr(mcp_oauth_adapter, "safe_ipc_call", Conductor().dispatch)
    assert await mcp_oauth_adapter._probe_daemon_status() == "unreachable"


async def test_status_says_what_watch_shows(daemon):
    status = await daemon.dispatch("daemon_status", {})
    assert status["session_count"] == 2
    assert 10 < status["ram_mb"] < 100_000
    assert {"idle_sec", "errors", "warnings", "opencode"} <= status.keys()  # the tray


async def test_an_adapter_from_before_the_update_still_gets_an_answer(monkeypatch):
    monkeypatch.setattr("mnemostroma.tools.read.ctx_active", AsyncMock(return_value={"intent_summary": "x"}))
    conductor = Conductor()
    conductor.ctx = MagicMock()
    assert await conductor.dispatch("ctx_active", {}) == {"intent_summary": "x"}
    assert not conductor._last_activity  # and it is no activity


async def test_stdio_adapter_starts_without_asking_the_daemon(tmp_path, monkeypatch):
    ipc = AsyncMock()
    monkeypatch.setattr(mcp_stdio_adapter, "_ipc_call", ipc)
    monkeypatch.setattr(mcp_stdio_adapter, "_CURRENT_SESSION_FILE", tmp_path / "current_session")
    monkeypatch.setattr(mcp_stdio_adapter.asyncio, "get_running_loop", MagicMock(side_effect=EOFError))
    with pytest.raises(EOFError):
        await mcp_stdio_adapter.main()
    assert (tmp_path / "current_session").read_text().startswith("passthrough-20")
    ipc.assert_not_called()


def test_deadlines_show_the_text_of_the_note():
    ctx = MagicMock(ram_index={}, anchor_index=None)
    ctx.urgency_index = {
        "sess_1": {"value": "pay the invoice", "deadline_ts": time.time() + 3600, "expired": False},
        "sess_2": {"value": "", "deadline_ts": None, "expired": False},
    }
    xml = ConductorProxy(ctx)._build_static_cache()
    assert "- pay the invoice (Due: " in xml
    assert "sess_1" not in xml
    assert "- sess_2" in xml


@pytest.mark.skipif(sys.platform == "win32", reason="curses")
async def test_watch_asks_for_the_status(tmp_path, monkeypatch):
    from mnemostroma.tools import watch
    asked, shown = [], []

    class Pool:
        def __init__(self, *a, **k): ...
        async def start(self): ...
        async def stop(self): ...
        async def call(self, name, args):
            asked.append(name)
            return {"session_count": 2, "ram_mb": 50.0}

    keys = iter([-1, ord("q")])
    monkeypatch.setattr("mnemostroma.ipc_pool.IPCPool", Pool)
    monkeypatch.setattr(watch, "IPCPool", Pool, raising=False)
    monkeypatch.setattr(watch, "_connect", lambda path: MagicMock())
    monkeypatch.setattr(watch, "_fetch", lambda conn, since: [{"component": "x"}])
    monkeypatch.setattr(watch, "curses", MagicMock())
    for name in dir(watch):  # the class that draws
        if isinstance(getattr(watch, name), type) and hasattr(getattr(watch, name), "draw"):
            monkeypatch.setattr(watch, name, lambda *a, **k: SimpleNamespace(draw=lambda logs, health, *r: shown.append(health)))
    await watch.run_watch_curses(MagicMock(getch=lambda: next(keys)), tmp_path / "logs.db", 0, 30)
    assert asked == ["daemon_status"]
    assert shown == [{"session_count": 2, "ram_mb": 50.0}]
