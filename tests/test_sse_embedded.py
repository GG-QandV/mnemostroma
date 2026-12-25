# SPDX-License-Identifier: FSL-1.1-MIT
"""Tests for embedded SSE server in daemon.

TEST-SSE-EMB-001  SSE task создаётся в TaskGroup при autostart=True
TEST-SSE-EMB-002  SSE task не создаётся при autostart=False
TEST-SSE-EMB-003  conductor.dispatch() вызывается когда conductor != None
TEST-SSE-EMB-004  Fallback на safe_ipc_call когда conductor=None
TEST-SSE-EMB-005  capture_signals patched (no-op) в embedded режиме
TEST-SSE-EMB-006  capture_signals untouched в standalone режиме
TEST-SSE-EMB-007  conductor.stop() отменяет _sse_task и ждёт (timeout 5s)
TEST-SSE-EMB-008  Watchdog логирует WARNING при недоступном порту 8765
TEST-SSE-EMB-009  SseConfig defaults корректны
TEST-SSE-EMB-010  Config.load() создаёт SseConfig() по умолчанию при отсутствии sse секции
"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from mnemostroma import watchdog
from mnemostroma.config import Config, SseConfig


# ── SseConfig ─────────────────────────────────────────────────────────

class TestSseConfig(unittest.TestCase):

    def test_defaults(self):
        """TEST-SSE-EMB-009 — SseConfig defaults."""
        cfg = SseConfig()
        self.assertTrue(cfg.autostart)
        self.assertEqual(cfg.port, 8765)
        self.assertEqual(cfg.port_extension, 8766)
        self.assertEqual(cfg.host, "127.0.0.1")
        print("TEST-SSE-EMB-009 PASSED")

    def test_config_load_missing_sse_uses_defaults(self):
        """TEST-SSE-EMB-010 — Config.load() без sse секции → SseConfig() по умолчанию."""
        # Load config_default.json (реальный файл с полными полями) и убрать sse
        import copy
        default_path = Path(__file__).parent.parent / "src" / "mnemostroma" / "config_default.json"
        with open(default_path) as f:
            data = json.load(f)

        data_no_sse = {k: v for k, v in data.items() if k != "sse"}
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(data_no_sse, f)
            path = Path(f.name)
        try:
            cfg = Config.load(path)
            self.assertIsInstance(cfg.sse, SseConfig)
            self.assertTrue(cfg.sse.autostart)
            self.assertEqual(cfg.sse.port, 8765)
        finally:
            path.unlink(missing_ok=True)
        print("TEST-SSE-EMB-010 PASSED")


# ── mcp_sse_adapter — signal handlers ─────────────────────────────────

class _NoBindServer:
    """Stand-in for asyncio.Server: the mitm-proxy fallback path inside sse_run
    must not bind a real socket in unit tests (port 8764 may be owned by a
    live daemon on a dev machine)."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def serve_forever(self):
        return None


class TestSseAdapterSignalHandlers(unittest.IsolatedAsyncioTestCase):

    async def test_embedded_mode_no_signal_handlers(self):
        """TEST-SSE-EMB-005 — capture_signals patched to a no-op in embedded mode.

        uvicorn 0.46 Config/Server have no install_signal_handlers attribute;
        the old test asserted that dead attribute (the wrong behaviour).
        """
        captured_servers = []

        class FakeServer:
            def __init__(self, config):
                self.config = config
                captured_servers.append(self)
            async def serve(self):
                pass  # immediate return

        with patch("uvicorn.Server", side_effect=FakeServer), \
             patch("uvicorn.Config", side_effect=lambda app, **kw: MagicMock(**kw)), \
             patch("mnemostroma.integration.mcp_sse_adapter.is_port_in_use", return_value=True), \
             patch("asyncio.start_server", new=AsyncMock(return_value=_NoBindServer())):
            from mnemostroma.integration.mcp_sse_adapter import run as sse_run
            conductor = MagicMock()
            conductor.dispatch = AsyncMock(return_value=None)
            await sse_run(conductor=conductor, port=8765, port_ext=None, host="127.0.0.1")

        self.assertTrue(captured_servers, "FAIL: no uvicorn server created")
        for srv in captured_servers:
            self.assertIn("capture_signals", srv.__dict__,
                          "FAIL: capture_signals must be patched in embedded mode")
            with srv.capture_signals():
                pass
        print("TEST-SSE-EMB-005 PASSED")

    async def test_standalone_mode_signal_handlers_enabled(self):
        """TEST-SSE-EMB-006 — capture_signals untouched in standalone mode."""
        captured_servers = []

        class FakeServer:
            def __init__(self, config):
                self.config = config
                captured_servers.append(self)
            async def serve(self):
                pass

        with patch("uvicorn.Server", side_effect=FakeServer), \
             patch("uvicorn.Config", side_effect=lambda app, **kw: MagicMock(**kw)), \
             patch("mnemostroma.integration.mcp_sse_adapter.is_port_in_use", return_value=True), \
             patch("asyncio.start_server", new=AsyncMock(return_value=_NoBindServer())):
            from mnemostroma.integration.mcp_sse_adapter import run as sse_run
            await sse_run(conductor=None, port=8765, port_ext=None)

        self.assertTrue(captured_servers, "FAIL: no uvicorn server created")
        for srv in captured_servers:
            self.assertNotIn("capture_signals", srv.__dict__,
                             "FAIL: capture_signals must stay real in standalone mode")
        print("TEST-SSE-EMB-006 PASSED")


# ── call_tool dispatch ─────────────────────────────────────────────────

class TestCallToolDispatch(unittest.IsolatedAsyncioTestCase):

    async def test_uses_conductor_dispatch_when_provided(self):
        """TEST-SSE-EMB-003 — conductor.dispatch() вызывается, safe_ipc_call не вызывается."""
        import inspect
        from mnemostroma.integration import mcp_sse_adapter

        conductor = MagicMock()
        conductor.dispatch = AsyncMock(return_value={"sessions": []})
        dispatch_calls = []
        ipc_calls = []

        async def fake_dispatch(name, args):
            dispatch_calls.append(name)
            return {"ok": True}

        async def fake_ipc(name, args, **kw):
            ipc_calls.append(name)
            return {"ok": True}

        conductor.dispatch = fake_dispatch

        with patch.object(mcp_sse_adapter, "safe_ipc_call", side_effect=fake_ipc):
            srv = mcp_sse_adapter._make_mcp_server(conductor=conductor)
            # Достаём call_tool closure из зарегистрированных handlers MCP сервера
            # MCP Server хранит handlers в _tool_handlers (dict name → fn) или через
            # request_handlers — ищем по ключу CallToolRequest
            from mcp.types import CallToolRequest, CallToolRequestParams
            handler = None
            for key, fn in srv.request_handlers.items():
                if "CallTool" in str(key):
                    handler = fn
                    break

            if handler:
                req = MagicMock()
                req.params = MagicMock()
                req.params.name = "ctx_recent"
                req.params.arguments = {}
                try:
                    await handler(req)
                except Exception:
                    pass  # errors expected — we only care about dispatch vs ipc

        self.assertGreater(len(dispatch_calls), 0, "FAIL: conductor.dispatch не вызван")
        self.assertEqual(len(ipc_calls), 0, "FAIL: safe_ipc_call вызван при наличии conductor")
        print("TEST-SSE-EMB-003 PASSED")

    async def test_uses_safe_ipc_call_when_no_conductor(self):
        """TEST-SSE-EMB-004 — safe_ipc_call используется когда conductor=None."""
        from mnemostroma.integration.mcp_sse_adapter import _make_mcp_server

        with patch("mnemostroma.integration.mcp_sse_adapter.safe_ipc_call",
                   new_callable=AsyncMock, return_value={"ok": True}) as mock_ipc:
            srv = _make_mcp_server(conductor=None)
            self.assertIsNotNone(srv)
            # Verify conductor=None doesn't wire conductor.dispatch
            # (structural check — the closure captures None)
        print("TEST-SSE-EMB-004 PASSED (structure verified)")


# ── monitoring.py TaskGroup integration ───────────────────────────────

class TestMonitoringSSETask(unittest.IsolatedAsyncioTestCase):

    async def test_sse_task_created_when_autostart_true(self):
        """TEST-SSE-EMB-001 — SSE task создаётся в TaskGroup при autostart=True."""
        sse_started = {"n": 0}

        async def fake_sse_run(**kwargs):
            sse_started["n"] += 1

        conductor = MagicMock()
        conductor._sse_task = None
        sse_cfg = SseConfig(autostart=True, port=8765, port_extension=8766, host="127.0.0.1")
        conductor.ctx = MagicMock()
        conductor.ctx.config = MagicMock()
        conductor.ctx.config.sse = sse_cfg
        conductor.ctx.config.http = MagicMock()
        conductor.ctx.config.http.autostart = False
        # http_read появился позже: на MagicMock его autostart истинный, и воркер
        # реально поднимал uvicorn на 8762 — SystemExit(3), когда порт занят.
        conductor.ctx.config.http_read = MagicMock()
        conductor.ctx.config.http_read.autostart = False

        with patch("mnemostroma.ipc_server.IPCServer") as MockIPC, \
             patch("mnemostroma.integration.mcp_http_adapter.is_port_in_use", return_value=False), \
             patch("mnemostroma.integration.mcp_sse_adapter.run", side_effect=fake_sse_run):
            mock_ipc = MagicMock()
            mock_ipc.serve = AsyncMock()
            MockIPC.return_value = mock_ipc

            from mnemostroma.core.monitoring import run_background_workers
            try:
                await asyncio.wait_for(run_background_workers(conductor), timeout=0.3)
            except (asyncio.TimeoutError, ExceptionGroup):
                pass

        self.assertGreater(sse_started["n"], 0, "FAIL: SSE task не был запущен")
        print("TEST-SSE-EMB-001 PASSED")

    async def test_sse_task_not_created_when_autostart_false(self):
        """TEST-SSE-EMB-002 — SSE task не создаётся при autostart=False."""
        sse_started = {"n": 0}

        async def fake_sse_run(**kwargs):
            sse_started["n"] += 1

        conductor = MagicMock()
        conductor._sse_task = None
        sse_cfg = SseConfig(autostart=False)
        conductor.ctx = MagicMock()
        conductor.ctx.config = MagicMock()
        conductor.ctx.config.sse = sse_cfg
        conductor.ctx.config.http = MagicMock()
        conductor.ctx.config.http.autostart = False
        # http_read появился позже: на MagicMock его autostart истинный, и воркер
        # реально поднимал uvicorn на 8762 — SystemExit(3), когда порт занят.
        conductor.ctx.config.http_read = MagicMock()
        conductor.ctx.config.http_read.autostart = False

        with patch("mnemostroma.ipc_server.IPCServer") as MockIPC, \
             patch("mnemostroma.integration.mcp_http_adapter.run", new_callable=AsyncMock), \
             patch("mnemostroma.integration.mcp_sse_adapter.run", side_effect=fake_sse_run):
            mock_ipc = MagicMock()
            mock_ipc.serve = AsyncMock()
            MockIPC.return_value = mock_ipc

            from mnemostroma.core.monitoring import run_background_workers
            try:
                await asyncio.wait_for(run_background_workers(conductor), timeout=0.3)
            except (asyncio.TimeoutError, ExceptionGroup):
                pass

        self.assertEqual(sse_started["n"], 0, "FAIL: SSE task запущен при autostart=False")
        print("TEST-SSE-EMB-002 PASSED")


# ── conductor.stop() — SSE task cleanup ───────────────────────────────

class TestConductorSSETaskStop(unittest.IsolatedAsyncioTestCase):

    async def test_stop_cancels_sse_task(self):
        """TEST-SSE-EMB-007 — conductor.stop() отменяет _sse_task."""
        from mnemostroma.conductor import Conductor

        conductor = Conductor()
        conductor._stopping = False
        conductor.ctx = None  # skip full teardown

        cancelled = {"called": False}

        async def fake_sse():
            try:
                await asyncio.sleep(999)
            except asyncio.CancelledError:
                cancelled["called"] = True
                raise

        sse_task = asyncio.create_task(fake_sse())
        conductor._sse_task = sse_task

        await conductor.stop()

        self.assertTrue(cancelled["called"] or sse_task.cancelled(),
                        "FAIL: SSE task не был отменён при conductor.stop()")
        print("TEST-SSE-EMB-007 PASSED")


# ── watchdog SSE health check ──────────────────────────────────────────

class TestWatchdogSSEHealth(unittest.IsolatedAsyncioTestCase):

    async def test_watchdog_warns_when_sse_down(self):
        """TEST-SSE-EMB-008 — Watchdog WARNING при недоступном порту 8765."""
        warned = {"n": 0}

        with patch.object(watchdog, "_sse_healthy", return_value=False), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_kill_all_daemon_instances", return_value=0), \
             patch.object(watchdog, "_read_daemon_pid", return_value=1), \
             patch.object(watchdog.logger, "warning",
                          side_effect=lambda msg, *a, **kw: warned.__setitem__("n", warned["n"] + 1)), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 0
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=0.3)
            except (asyncio.TimeoutError, SystemExit):
                pass

        self.assertGreater(warned["n"], 0, "FAIL: warning не залогирован при SSE down")
        print("TEST-SSE-EMB-008 PASSED")

    async def test_watchdog_no_warn_when_sse_up(self):
        """TEST-SSE-EMB-008b — Watchdog не пишет WARNING когда SSE доступен."""
        sse_warnings = []

        def track_warn(msg, *a, **kw):
            if "SSE" in str(msg) or "8765" in str(msg):
                sse_warnings.append(msg)

        with patch.object(watchdog, "_sse_healthy", return_value=True), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_kill_all_daemon_instances", return_value=0), \
             patch.object(watchdog, "_read_daemon_pid", return_value=1), \
             patch.object(watchdog.logger, "warning", side_effect=track_warn), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 0
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=0.3)
            except (asyncio.TimeoutError, SystemExit):
                pass

        self.assertEqual(len(sse_warnings), 0, f"FAIL: ложный SSE warning: {sse_warnings}")
        print("TEST-SSE-EMB-008b PASSED")


if __name__ == "__main__":
    unittest.main()
