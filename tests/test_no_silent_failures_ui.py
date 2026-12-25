"""Silent-failure fixes: message appears, caller still survives (except where it already raised)."""
import asyncio
import json
import logging
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import psutil
import pytest

from mnemostroma.cli import commands
from mnemostroma.gateway.openai_facade import OpenAICompatibleFacade
from mnemostroma.integration import common
from mnemostroma.integration import mcp_stdio_adapter
from mnemostroma.integration import mnemo_mitm_proxy
from mnemostroma.integration.tunnel.providers.serveo import _load_saved_proc
from mnemostroma.memory.daemon_metrics import PulseWriter
from mnemostroma.proxy import tunnel as proxy_tunnel
from mnemostroma.tools.admin import ctx_pulse


# ── cli/commands ──────────────────────────────────────────────────────

def test_read_pid_corrupt_warns_and_returns_none(tmp_path, caplog):
    p = tmp_path / "daemon.pid"
    p.write_text("not-a-pid", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="mnemostroma"):
        assert commands._read_pid_from_file(p) is None
    assert "unreadable pid file" in caplog.text


def test_remove_pid_oserror_logged_debug_and_survives(caplog):
    bad = Mock()
    bad.unlink.side_effect = PermissionError("denied")
    with caplog.at_level(logging.DEBUG, logger="mnemostroma"):
        commands._remove_pid(bad)  # must not raise
    assert "failed to remove pid file" in caplog.text


def test_ensure_pid_file_write_failure_logged_and_tries_next(tmp_path, monkeypatch, caplog):
    pid_path = tmp_path / "daemon.pid"
    procs = [types.SimpleNamespace(pid=1111), types.SimpleNamespace(pid=2222)]
    monkeypatch.setattr(commands, "iter_daemon_processes", lambda skip_pids=set(): iter(procs))
    monkeypatch.setattr(commands, "uses_our_home", lambda p: True)
    real_write = Path.write_text
    calls = {"n": 0}

    def flaky_write(self, data, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        return real_write(self, data, *a, **kw)

    monkeypatch.setattr(Path, "write_text", flaky_write)
    with caplog.at_level(logging.DEBUG, logger="mnemostroma"):
        commands._ensure_pid_file(tmp_path)
    assert "failed to restore pid file for pid 1111" in caplog.text
    assert pid_path.read_text(encoding="utf-8") == "2222"


def test_is_active_socket_failure_warns_and_returns_false(monkeypatch, caplog):
    monkeypatch.setattr(psutil, "net_connections", Mock(side_effect=psutil.AccessDenied(pid=5)))
    with caplog.at_level(logging.WARNING, logger="mnemostroma"):
        assert commands._is_active_socket(5) is False
    assert "failed to check socket ownership for pid 5" in caplog.text


def test_windows_preflight_poll_failure_is_printed(monkeypatch, capsys):
    def fake_which(name):
        return "/usr/bin/mnemostroma" if name == "mnemostroma" else "powershell"

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(commands.subprocess, "run", Mock(side_effect=OSError("no powershell")))
    commands._windows_preflight()
    assert "could not check PowerShell ExecutionPolicy" in capsys.readouterr().out


class _FakeDaemonProc:
    pid = 777

    def create_time(self):
        return 0.0

    def terminate(self):
        raise psutil.NoSuchProcess(pid=self.pid)

    def kill(self):
        raise psutil.NoSuchProcess(pid=self.pid)

    def is_running(self):
        return False

    def wait(self, timeout=None):
        return 0


def test_cleanup_kill_failure_warns_and_returns(monkeypatch, caplog):
    monkeypatch.setattr(commands, "_find_mnemo_processes", lambda: [_FakeDaemonProc()])
    monkeypatch.setattr(commands, "_get_uptime", lambda pid: "1m")
    monkeypatch.setattr(commands, "_is_active_socket", lambda pid: False)
    with caplog.at_level(logging.WARNING, logger="mnemostroma"):
        assert commands._cmd_cleanup(["--silent"]) is False
    assert "failed to stop daemon pid 777" in caplog.text


def test_cleanup_adapter_kill_failure_logged_debug(monkeypatch, caplog):
    daemon = _FakeDaemonProc()
    daemon.kill = Mock()  # main daemon stop succeeds here
    daemon.terminate = Mock()
    adapter = types.SimpleNamespace(
        pid=888,
        info={"cmdline": ["python", "-m", "mnemostroma.integration.mcp_stdio_adapter"]},
        kill=Mock(side_effect=psutil.NoSuchProcess(pid=888)),
        environ=dict,
    )
    monkeypatch.setattr(commands, "_find_mnemo_processes", lambda: [daemon])
    monkeypatch.setattr(commands, "_get_uptime", lambda pid: "1m")
    monkeypatch.setattr(commands, "_is_active_socket", lambda pid: False)
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: iter([adapter]))
    with caplog.at_level(logging.DEBUG, logger="mnemostroma"):
        commands._cmd_cleanup(["--silent", "--full"])
    assert "skipping adapter pid 888" in caplog.text


def test_print_status_corrupt_status_json_prints_unavailable(tmp_path, monkeypatch, capsys):
    pid_path = tmp_path / "daemon.pid"
    (tmp_path / "status.json").write_text("not json", encoding="utf-8")
    monkeypatch.setattr(commands, "get_daemon_status", lambda p=None: {"status": "running", "pid": 42})
    commands._print_status(pid_path)
    assert "Status details unavailable" in capsys.readouterr().out


# ── gateway/openai_facade ─────────────────────────────────────────────

def test_extract_sse_malformed_line_logged_and_good_line_kept(caplog):
    chunk = b'data: not json\n\ndata: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
    with caplog.at_level(logging.DEBUG, logger="mnemostroma.gateway.openai_facade"):
        frag = OpenAICompatibleFacade._extract_sse_text_fragment(chunk)
    assert frag == "hel"
    assert "skipping malformed SSE data line" in caplog.text


# ── integration/common ────────────────────────────────────────────────

def test_atomic_token_loader_temp_unlink_failure_warns_and_raises(tmp_path, monkeypatch, caplog):
    token_path = tmp_path / "token"
    monkeypatch.setattr(common.os, "replace", Mock(side_effect=OSError("replace failed")))

    def bad_unlink(self, *a, **kw):
        raise PermissionError("cannot unlink")

    monkeypatch.setattr(Path, "unlink", bad_unlink)
    with caplog.at_level(logging.WARNING, logger="mnemostroma.integration.common"):
        with pytest.raises(RuntimeError, match="Failed to write token file"):
            common.atomic_token_loader(token_path, "test token")
    assert "failed to remove temp token file" in caplog.text


@pytest.mark.asyncio
async def test_safe_ipc_call_close_failure_logged_debug_and_result_kept(tmp_path, monkeypatch, caplog):
    sock = tmp_path / "daemon.sock"
    sock.touch()
    monkeypatch.setattr(common, "_SOCKET_PATH", sock)
    reader = Mock()
    reader.readline = AsyncMock(return_value=b'{"result": 42}\n')
    writer = Mock()
    writer.get_extra_info.return_value = None
    writer.write = Mock()
    writer.drain = AsyncMock()
    writer.close = Mock()
    writer.wait_closed = AsyncMock(side_effect=ConnectionResetError("gone"))

    async def fake_open(*a, **kw):
        return reader, writer

    monkeypatch.setattr(common.asyncio, "open_unix_connection", fake_open)
    with caplog.at_level(logging.DEBUG, logger="mnemostroma.integration.common"):
        result = await common.safe_ipc_call("tool", {})
    assert result == 42
    assert "error closing IPC writer" in caplog.text


# ── mcp_stdio_adapter: stdout is the protocol ─────────────────────────

@pytest.mark.asyncio
async def test_mcp_ipc_call_close_failure_logged_and_stdout_clean(monkeypatch, caplog, capsys):
    reader = Mock()
    reader.readline = AsyncMock(return_value=b'{"result": 7}\n')
    writer = Mock()
    writer.write = Mock()
    writer.drain = AsyncMock()
    writer.close = Mock()
    writer.wait_closed = AsyncMock(side_effect=OSError("closed"))
    monkeypatch.setattr(mcp_stdio_adapter, "_open_connection", AsyncMock(return_value=(reader, writer)))
    with caplog.at_level(logging.WARNING, logger="mnemostroma.mcp_adapter"):
        result = await mcp_stdio_adapter._ipc_call("tool", {})
    assert result == 7
    assert "error closing IPC writer" in caplog.text
    assert capsys.readouterr().out == ""


# ── mitm / proxy close-quietly (debug cleanup) ────────────────────────

@pytest.mark.asyncio
async def test_mitm_close_quietly_oserror_logged_debug(caplog):
    writer = Mock()
    writer.close = Mock()
    writer.wait_closed = AsyncMock(side_effect=ConnectionResetError("gone"))
    with caplog.at_level(logging.DEBUG, logger="mnemostroma.mitm_proxy"):
        await mnemo_mitm_proxy._close_quietly(writer)
    assert "error closing writer" in caplog.text


@pytest.mark.asyncio
async def test_proxy_close_quietly_oserror_logged_debug(caplog):
    writer = Mock()
    writer.close = Mock()
    writer.wait_closed = AsyncMock(side_effect=TimeoutError("timed out"))
    with caplog.at_level(logging.DEBUG, logger="mnemostroma.proxy.tunnel"):
        await proxy_tunnel._close_quietly(writer)
    assert "error closing writer" in caplog.text


# ── serveo saved pid ──────────────────────────────────────────────────

def test_load_saved_proc_corrupt_pid_warns_and_clears_file(monkeypatch, caplog):
    pid_file = Path.home() / ".mnemostroma" / "serveo_tunnel.pid"
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text("not-a-pid", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="mnemostroma.tunnel.providers.serveo"):
        assert _load_saved_proc() is None
    assert "discarding saved serveo pid file" in caplog.text
    assert not pid_file.exists()


# ── daemon_metrics / admin RSS ────────────────────────────────────────

def _metrics_ctx():
    return types.SimpleNamespace(
        ram_index={},
        urgency_index={},
        config=types.SimpleNamespace(resources=types.SimpleNamespace(ram_budget_mb=1000.0)),
    )


def test_pulse_writer_rss_failure_warns_once_and_writes_zero(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr("mnemostroma.memory.daemon_metrics.PULSE_PATH", tmp_path / "pulse.json")
    monkeypatch.setattr(psutil, "Process", Mock(side_effect=psutil.NoSuchProcess(pid=1)))
    writer = PulseWriter(_metrics_ctx())
    with caplog.at_level(logging.WARNING, logger="mnemostroma.daemon_metrics"):
        writer._write()
        writer._write()  # second tick: same condition, must not warn again
    assert caplog.text.count("failed to read RSS") == 1
    payload = json.loads((tmp_path / "pulse.json").read_text())
    assert payload["ram_mb"] == 0.0


@pytest.mark.asyncio
async def test_ctx_pulse_rss_failure_logged_debug_and_ram_zero(monkeypatch, caplog):
    monkeypatch.setattr(psutil, "Process", Mock(side_effect=psutil.AccessDenied(pid=1)))
    ctx = _metrics_ctx()
    with caplog.at_level(logging.DEBUG, logger="mnemostroma.tools.admin"):
        result = await ctx_pulse(ctx)
    assert result["ram_mb"] == 0.0
    assert "failed to read RSS" in caplog.text


# ── tray_old_pystray notification ─────────────────────────────────────

def test_tray_old_notification_failure_printed(monkeypatch, capsys):
    captured = {}

    class FakeMenuItem:
        def __init__(self, text, cb):
            self.text, self.cb = text, cb

    class FakeMenu(list):
        SEPARATOR = object()

        def __init__(self, *items):
            super().__init__(items)

    class FakeIcon:
        def __init__(self, **kw):
            captured["icon"] = self
            captured["menu"] = kw["menu"]

        def run(self):
            pass

    fake_pystray = types.ModuleType("pystray")
    fake_pystray.Menu = FakeMenu
    fake_pystray.MenuItem = FakeMenuItem
    fake_pystray.Icon = FakeIcon
    fake_pil = types.ModuleType("PIL")
    fake_pil.Image = types.ModuleType("PIL.Image")
    fake_pil.Image.new = Mock(return_value=Mock())
    fake_pil.ImageDraw = types.ModuleType("PIL.ImageDraw")
    fake_pil.ImageDraw.Draw = Mock(return_value=Mock())
    monkeypatch.setitem(sys.modules, "pystray", fake_pystray)
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_pil.Image)
    monkeypatch.setitem(sys.modules, "PIL.ImageDraw", fake_pil.ImageDraw)

    from mnemostroma.tools.tray_old_pystray import run_tray

    run_tray(Path("/nonexistent/logs.db"), interval=60)
    status_cb = next(cb for text, cb in [(i.text, i.cb) for i in captured["menu"] if hasattr(i, "cb")] if text == "Status")
    bad_icon = Mock()
    bad_icon.notify.side_effect = RuntimeError("no notifications")
    status_cb(bad_icon, None)  # must survive
    assert "Notification failed" in capsys.readouterr().out


# ── tray_pyqt polling (expected, caller reports timeout) ──────────────

def test_wait_for_adapter_polls_through_errors_and_returns_false(monkeypatch):
    pytest.importorskip("PyQt6")
    import urllib.error
    import urllib.request

    from mnemostroma.tools import tray_pyqt

    monkeypatch.setattr(tray_pyqt, "_ADAPTER_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(
        urllib.request, "urlopen",
        Mock(side_effect=urllib.error.URLError("refused")),
    )
    assert tray_pyqt._wait_for_adapter(9999, timeout=0.05) is False
