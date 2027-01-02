# SPDX-License-Identifier: FSL-1.1-MIT
"""Tests for fix-restart-linux v1.1 spec.

Covers:
- ipc_server: daemon.ready written after bind (Unix + TCP fallback)
- ipc_server: daemon.ready contains valid timestamp
- commands._run_daemon: stale ready cleared at start (КП-3)
- commands._run_daemon: ready cleared in finally (clean exit + exception)
- commands._cmd_on: stale guard before Popen
- commands._cmd_on: success when ready file appears
- commands._cmd_on: early exit when process dies before ready
- commands._cmd_on: timeout warning when process alive but ready never appears
- commands._cmd_off: ready cleared after SIGTERM success
- commands._cmd_off: ready cleared after SIGKILL
- cleanup.restart_daemon_services: calls systemctl when available
- cleanup.restart_daemon_services: fallback to _cmd_off/_cmd_on when no systemctl
- cleanup.stop_services: mnemostroma-sse.service NOT in list
- cleanup.stop_services: mnemostroma-ui.service still in list
- cleanup.start_services: mnemostroma-tunnel.service in list
"""
import asyncio
import sys
import tempfile
import time
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch, call


# ── Helpers ───────────────────────────────────────────────────────────────────

def _tmp_mnemo(tmp_path: Path) -> Path:
    d = tmp_path / ".mnemostroma"
    d.mkdir()
    return d


# ═══════════════════════════════════════════════════════════════════════════════
# ipc_server — daemon.ready
# ═══════════════════════════════════════════════════════════════════════════════

class TestIpcServerReadyFile:

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform == "win32", reason="Unix socket only")
    async def test_ready_written_after_unix_bind(self, tmp_path):
        """daemon.ready appears after successful Unix socket bind."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        sock  = mnemo / "daemon.sock"

        import mnemostroma.ipc_server as ipc_mod
        conductor = MagicMock()
        conductor.dispatch = AsyncMock(return_value={})
        server = ipc_mod.IPCServer(conductor)

        with patch.object(ipc_mod, "_READY_FILE", ready), \
             patch.object(ipc_mod, "SOCKET_PATH", sock):
            task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.1)
            assert ready.exists(), "daemon.ready not created after Unix bind"
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform == "win32", reason="Unix socket only")
    async def test_ready_timestamp_is_valid_int(self, tmp_path):
        """daemon.ready contains a parseable unix timestamp close to now."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        sock  = mnemo / "daemon.sock"

        import mnemostroma.ipc_server as ipc_mod
        conductor = MagicMock()
        conductor.dispatch = AsyncMock(return_value={})
        server = ipc_mod.IPCServer(conductor)

        before = int(time.time())
        with patch.object(ipc_mod, "_READY_FILE", ready), \
             patch.object(ipc_mod, "SOCKET_PATH", sock):
            task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.1)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        assert ready.exists()
        ts = int(ready.read_text().strip())
        assert before <= ts <= int(time.time()) + 1

    @pytest.mark.asyncio
    @pytest.mark.skipif(sys.platform == "win32", reason="Unix socket only")
    async def test_ready_written_on_tcp_fallback(self, tmp_path):
        """daemon.ready is written even when Unix socket fails and TCP fallback is used."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        sock  = mnemo / "daemon.sock"

        import mnemostroma.ipc_server as ipc_mod

        conductor = MagicMock()
        conductor.dispatch = AsyncMock(return_value={})
        server = ipc_mod.IPCServer(conductor)

        # Build a fake AbstractServer that can be used as async context manager
        class _FakeServer:
            async def serve_forever(self):
                await asyncio.sleep(10)  # blocks until cancelled

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        fake_server = _FakeServer()

        async def failing_unix(*a, **kw):
            raise OSError("test: unix socket unavailable")

        async def fake_tcp(*a, **kw):
            return fake_server

        with patch.object(ipc_mod, "_READY_FILE", ready), \
             patch.object(ipc_mod, "SOCKET_PATH", sock), \
             patch("mnemostroma.ipc_server.asyncio.start_unix_server", side_effect=failing_unix), \
             patch("mnemostroma.ipc_server.asyncio.start_server", side_effect=fake_tcp):
            task = asyncio.create_task(server.serve())
            await asyncio.sleep(0.1)
            assert ready.exists(), "daemon.ready not created after TCP fallback bind"
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


# ═══════════════════════════════════════════════════════════════════════════════
# commands._run_daemon — ready file lifecycle
# ═══════════════════════════════════════════════════════════════════════════════

class TestRunDaemonReadyFile:

    @pytest.mark.asyncio
    async def test_stale_ready_cleared_at_start(self, tmp_path):
        """КП-3: _run_daemon clears daemon.ready at entry (guards against SIGKILL leaving stale file)."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        ready.write_text("99999")  # stale file from previous crash

        import mnemostroma.cli.commands as cmd_mod

        async def boom(*a, **kw):
            raise RuntimeError("bootstrap intentionally failed")

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_PID_FILE", mnemo / "daemon.pid"), \
             patch.object(cmd_mod, "_write_pid"), \
             patch.object(cmd_mod, "_remove_pid"), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch("mnemostroma.core.bootstrap.bootstrap", side_effect=boom):
            # _run_daemon now re-raises bootstrap failures (exit code must
            # tell systemd to restart), ready is still cleared in finally.
            with pytest.raises(RuntimeError, match="bootstrap intentionally failed"):
                await cmd_mod._run_daemon(
                    config_path=str(mnemo / "config.json"),
                    db_path=str(mnemo / "db"),
                    model_dir=str(mnemo / "models"),
                )

        assert not ready.exists(), "stale daemon.ready should be cleared on _run_daemon entry"

    @pytest.mark.asyncio
    async def test_ready_cleared_in_finally_on_exception(self, tmp_path):
        """daemon.ready is deleted in finally even when bootstrap raises."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"

        import mnemostroma.cli.commands as cmd_mod

        async def bootstrap_then_write(*a, **kw):
            ready.write_text(str(int(time.time())))  # simulate ipc_server writing it
            raise RuntimeError("crash after ready")

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_PID_FILE", mnemo / "daemon.pid"), \
             patch.object(cmd_mod, "_write_pid"), \
             patch.object(cmd_mod, "_remove_pid"), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch("mnemostroma.core.bootstrap.bootstrap", side_effect=bootstrap_then_write):
            with pytest.raises(RuntimeError, match="crash after ready"):
                await cmd_mod._run_daemon(
                    config_path=str(mnemo / "config.json"),
                    db_path=str(mnemo / "db"),
                    model_dir=str(mnemo / "models"),
                )

        assert not ready.exists(), "daemon.ready must be cleared in finally"

    @pytest.mark.asyncio
    async def test_ready_cleared_in_finally_on_cancel(self, tmp_path):
        """daemon.ready is deleted in finally on CancelledError (graceful shutdown)."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"

        import mnemostroma.cli.commands as cmd_mod

        async def bootstrap_blocks(*a, **kw):
            ready.write_text(str(int(time.time())))
            await asyncio.sleep(10)  # blocks until cancelled

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_PID_FILE", mnemo / "daemon.pid"), \
             patch.object(cmd_mod, "_write_pid"), \
             patch.object(cmd_mod, "_remove_pid"), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch("mnemostroma.core.bootstrap.bootstrap", side_effect=bootstrap_blocks):
            task = asyncio.create_task(cmd_mod._run_daemon(
                config_path=str(mnemo / "config.json"),
                db_path=str(mnemo / "db"),
                model_dir=str(mnemo / "models"),
            ))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        assert not ready.exists(), "daemon.ready must be cleared on CancelledError"


# ═══════════════════════════════════════════════════════════════════════════════
# commands._cmd_on — poll loop
# ═══════════════════════════════════════════════════════════════════════════════

class TestCmdOnPollLoop:

    def _patch_cmd_on(self, cmd_mod, mnemo, proc_mock):
        """Context manager stack for _cmd_on patches."""
        import contextlib
        return contextlib.ExitStack()

    def test_stale_ready_removed_before_popen(self, tmp_path):
        """_cmd_on removes daemon.ready before launching subprocess (stale guard)."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        ready.write_text("stale")

        import mnemostroma.cli.commands as cmd_mod

        proc = MagicMock()
        proc.pid = 9999
        proc.poll.return_value = None  # process alive

        # ready file appears after first sleep (simulate daemon writing it)
        sleep_count = [0]
        orig_sleep = time.sleep

        def fake_sleep(s):
            sleep_count[0] += 1
            if sleep_count[0] == 1:
                ready.write_text(str(int(time.time())))

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch.object(cmd_mod, "_cmd_cleanup", return_value=False), \
             patch.object(cmd_mod, "_check_environment_ready"), \
             patch.object(cmd_mod, "_systemd_units", return_value=[]), \
             patch.object(cmd_mod.autostart, "installed", return_value=False), \
             patch.object(cmd_mod, "_BANNER", ""), \
             patch("subprocess.Popen", return_value=proc), \
             patch("time.sleep", side_effect=fake_sleep), \
             patch.object(cmd_mod, "_time") as mock_time:
            mock_time.time.side_effect = [0, 0, 1, 2]  # deadline not hit
            mock_time.sleep = fake_sleep
            # Verify stale file was gone before Popen and ready appeared after
            removed_before_popen = [False]
            orig_popen = __import__("subprocess").Popen

            def check_popen(*a, **kw):
                removed_before_popen[0] = not ready.exists()
                return proc

            with patch("subprocess.Popen", side_effect=check_popen):
                try:
                    cmd_mod._cmd_on()
                except SystemExit:
                    pass

            assert removed_before_popen[0], "daemon.ready was not removed before Popen"

    def test_returns_when_ready_file_appears(self, tmp_path):
        """_cmd_on returns normally when daemon.ready is created during poll."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"

        import mnemostroma.cli.commands as cmd_mod

        proc = MagicMock()
        proc.pid = 1234
        proc.poll.return_value = None

        sleep_count = [0]

        def fake_sleep(s):
            sleep_count[0] += 1
            if sleep_count[0] == 2:
                ready.write_text(str(int(time.time())))

        # time() calls: deadline assignment + 3 loop checks (enough for 2 sleeps)
        time_vals = iter([0, 1, 2, 3, 4, 5, 6])

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch.object(cmd_mod, "_cmd_cleanup", return_value=False), \
             patch.object(cmd_mod, "_check_environment_ready"), \
             patch.object(cmd_mod, "_systemd_units", return_value=[]), \
             patch.object(cmd_mod.autostart, "installed", return_value=False), \
             patch.object(cmd_mod, "_BANNER", ""), \
             patch("subprocess.Popen", return_value=proc), \
             patch.object(cmd_mod._time, "sleep", side_effect=fake_sleep), \
             patch.object(cmd_mod._time, "time", side_effect=time_vals):
            cmd_mod._cmd_on()  # must not raise or sys.exit

        assert sleep_count[0] >= 2

    def test_exits_when_process_dies_before_ready(self, tmp_path):
        """_cmd_on calls sys.exit(1) when process exits without writing ready."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"

        import mnemostroma.cli.commands as cmd_mod

        proc = MagicMock()
        proc.pid = 5678
        proc.poll.side_effect = [None, 1]  # alive first check, then dead

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch.object(cmd_mod, "_cmd_cleanup", return_value=False), \
             patch.object(cmd_mod, "_check_environment_ready"), \
             patch.object(cmd_mod, "_systemd_units", return_value=[]), \
             patch.object(cmd_mod.autostart, "installed", return_value=False), \
             patch.object(cmd_mod, "_BANNER", ""), \
             patch("subprocess.Popen", return_value=proc), \
             patch.object(cmd_mod._time, "sleep"), \
             patch.object(cmd_mod._time, "time", side_effect=[0, 1, 2]):
            with pytest.raises(SystemExit) as exc:
                cmd_mod._cmd_on()
            assert exc.value.code == 1

    def test_warning_on_timeout_process_alive(self, tmp_path, capsys):
        """_cmd_on prints timeout warning (not sys.exit) when process alive but ready never comes."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"

        import mnemostroma.cli.commands as cmd_mod

        proc = MagicMock()
        proc.pid = 4242
        proc.poll.return_value = None  # always alive

        # time() exceeds deadline immediately after first check
        time_vals = [0, 0, 61]  # start, loop entry, loop check → exceeds deadline

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_find_mnemo_processes", return_value=[]), \
             patch.object(cmd_mod, "_cmd_cleanup", return_value=False), \
             patch.object(cmd_mod, "_check_environment_ready"), \
             patch.object(cmd_mod, "_systemd_units", return_value=[]), \
             patch.object(cmd_mod.autostart, "installed", return_value=False), \
             patch.object(cmd_mod, "_BANNER", ""), \
             patch("subprocess.Popen", return_value=proc), \
             patch.object(cmd_mod._time, "sleep"), \
             patch.object(cmd_mod._time, "time", side_effect=time_vals):
            cmd_mod._cmd_on()  # must NOT raise SystemExit

        out = capsys.readouterr().out
        assert "60s" in out or "not ready" in out


# ═══════════════════════════════════════════════════════════════════════════════
# commands._cmd_off — ready file cleanup
# ═══════════════════════════════════════════════════════════════════════════════

class TestCmdOffReadyFile:

    def test_ready_removed_after_sigterm_success(self, tmp_path):
        """_cmd_off removes daemon.ready when process stops on SIGTERM."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        ready.write_text("123")

        import mnemostroma.cli.commands as cmd_mod

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_read_pid", return_value=9999), \
             patch.object(cmd_mod, "_is_process_alive", side_effect=[True, False]), \
             patch.object(cmd_mod, "_remove_pid_safe"), \
             patch("os.kill"):
            import time as _t
            with patch.object(_t, "sleep"):
                cmd_mod._cmd_off()

        assert not ready.exists(), "daemon.ready must be removed after SIGTERM stop"

    def test_ready_removed_after_sigkill(self, tmp_path):
        """_cmd_off removes daemon.ready after SIGKILL fallback."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        ready.write_text("456")

        import mnemostroma.cli.commands as cmd_mod

        # _is_process_alive always True → SIGTERM loop exhausts → SIGKILL path
        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_read_pid", return_value=9999), \
             patch.object(cmd_mod, "_is_process_alive", return_value=True), \
             patch.object(cmd_mod, "_remove_pid_safe"), \
             patch("os.kill"):
            import time as _t
            with patch.object(_t, "sleep"):
                cmd_mod._cmd_off()

        assert not ready.exists(), "daemon.ready must be removed after SIGKILL"

    def test_ready_missing_ok_when_not_exists(self, tmp_path):
        """_cmd_off does not raise if daemon.ready is already absent."""
        mnemo = _tmp_mnemo(tmp_path)
        ready = mnemo / "daemon.ready"
        # do NOT create the file

        import mnemostroma.cli.commands as cmd_mod

        with patch.object(cmd_mod, "_MNEMO_DIR", mnemo), \
             patch.object(cmd_mod, "_READY_FILE", ready), \
             patch.object(cmd_mod, "_read_pid", return_value=9999), \
             patch.object(cmd_mod, "_is_process_alive", side_effect=[True, False]), \
             patch.object(cmd_mod, "_remove_pid_safe"), \
             patch("os.kill"):
            import time as _t
            with patch.object(_t, "sleep"):
                cmd_mod._cmd_off()  # must not raise FileNotFoundError


# ═══════════════════════════════════════════════════════════════════════════════
# cleanup — restart_daemon_services
# ═══════════════════════════════════════════════════════════════════════════════

class TestRestartDaemonServices:

    def test_calls_systemctl_when_available(self):
        """restart_daemon_services calls systemctl restart when systemctl is on PATH."""
        from mnemostroma.tools import cleanup

        with patch("shutil.which", return_value="/bin/systemctl"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run") as mock_run:
            cleanup.restart_daemon_services()

        mock_run.assert_called_once_with(
            ["systemctl", "--user", "restart", "mnemostroma-daemon"],
            capture_output=True,
        )

    def test_no_is_active_check(self):
        """restart_daemon_services does NOT call systemctl is-active (КП-9: dead code removed)."""
        from mnemostroma.tools import cleanup

        calls = []
        def record_run(cmd, **kw):
            calls.append(cmd)
            return MagicMock(returncode=0)

        with patch("shutil.which", return_value="/bin/systemctl"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run", side_effect=record_run):
            cleanup.restart_daemon_services()

        subcmds = [c[2] for c in calls if len(c) > 2]  # extract subcommand
        assert "is-active" not in subcmds, "is-active must not be called"
        assert any("restart" in c for c in calls[0]), "restart must be called"

    def test_fallback_when_no_systemctl(self):
        """restart_daemon_services falls back to _cmd_off + _cmd_on when systemctl absent."""
        from mnemostroma.tools import cleanup

        called = []

        def fake_off():
            called.append("off")

        def fake_on():
            called.append("on")

        with patch("shutil.which", return_value=None), \
             patch("sys.platform", "linux"), \
             patch("mnemostroma.cli.commands._cmd_off", fake_off), \
             patch("mnemostroma.cli.commands._cmd_on", fake_on), \
             patch("time.sleep"):
            cleanup.restart_daemon_services()

        assert called == ["off", "on"]

    def test_fallback_on_windows(self):
        """restart_daemon_services uses fallback on Windows (no systemctl path)."""
        from mnemostroma.tools import cleanup

        called = []

        with patch("sys.platform", "win32"), \
             patch("mnemostroma.cli.commands._cmd_off", lambda: called.append("off")), \
             patch("mnemostroma.cli.commands._cmd_on", lambda: called.append("on")), \
             patch("time.sleep"):
            cleanup.restart_daemon_services()

        assert "off" in called and "on" in called

    def test_systemctl_exception_is_caught(self):
        """restart_daemon_services catches subprocess exceptions without propagating."""
        from mnemostroma.tools import cleanup

        with patch("shutil.which", return_value="/bin/systemctl"), \
             patch("sys.platform", "linux"), \
             patch("subprocess.run", side_effect=Exception("systemctl exploded")):
            cleanup.restart_daemon_services()  # must not raise


# ═══════════════════════════════════════════════════════════════════════════════
# cleanup — stop_services / start_services list correctness
# ═══════════════════════════════════════════════════════════════════════════════

class TestServiceLists:

    def _collect_stopped(self):
        """Run stop_services() and collect all service names passed to systemctl stop."""
        from mnemostroma.tools import cleanup
        stopped = []

        def fake_run(cmd, **kw):
            if "stop" in cmd:
                stopped.append(cmd[-1])
            return MagicMock(returncode=0)

        with patch("sys.platform", "linux"), \
             patch("subprocess.run", side_effect=fake_run):
            cleanup.stop_services()

        return stopped

    def _collect_started(self):
        """Run start_services() and collect all service names passed to systemctl start."""
        from mnemostroma.tools import cleanup
        started = []

        def fake_run(cmd, **kw):
            if "start" in cmd:
                started.append(cmd[-1])
            return MagicMock(returncode=0)

        with patch("sys.platform", "linux"), \
             patch("subprocess.run", side_effect=fake_run):
            cleanup.start_services()

        return started

    def test_sse_service_not_in_stop_list(self):
        """B2 fix: mnemostroma-sse.service removed from stop_services() (SSE embedded in daemon)."""
        stopped = self._collect_stopped()
        assert "mnemostroma-sse.service" not in stopped

    def test_ui_service_still_in_stop_list(self):
        """emergency_cleanup invariant: mnemostroma-ui.service still stopped (intentional for full reset)."""
        stopped = self._collect_stopped()
        assert "mnemostroma-ui.service" in stopped

    def test_tunnel_service_in_stop_list(self):
        """mnemostroma-tunnel.service is stopped (was already present)."""
        stopped = self._collect_stopped()
        assert "mnemostroma-tunnel.service" in stopped

    def test_tunnel_service_in_start_list(self):
        """B3 fix: mnemostroma-tunnel.service added to start_services()."""
        started = self._collect_started()
        assert "mnemostroma-tunnel.service" in started

    def test_daemon_proxy_watchdog_in_start_list(self):
        """Core services still present in start_services()."""
        started = self._collect_started()
        assert "mnemostroma-daemon.service" in started
        assert "mnemostroma-proxy.service" in started
        assert "mnemostroma-watchdog.service" in started

    def test_sse_service_not_in_start_list(self):
        """mnemostroma-sse.service not started (SSE is embedded in daemon)."""
        started = self._collect_started()
        assert "mnemostroma-sse.service" not in started
