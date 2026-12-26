# SPDX-License-Identifier: FSL-1.1-MIT
"""Single-instance tunnel lock, CLI tunnel start/restart, and tray actions."""
import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mnemostroma.core.instance_lock import InstanceLock
from mnemostroma.cli import commands
from mnemostroma.integration.tunnel import manager, state
from mnemostroma.integration.tunnel.providers.serveo import ServeoTunnelManager

# Stub Qt only if the tray module has not been imported yet (other test files
# install their own stubs when they load first).
if "mnemostroma.tools.tray_pyqt" not in sys.modules:
    class _Dummy:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            return MagicMock()

    class _TrayIcon(_Dummy):
        MessageIcon = SimpleNamespace(Information=MagicMock(), Warning=MagicMock())

    sys.modules["PyQt6"] = MagicMock()
    sys.modules["PyQt6.QtWidgets"] = SimpleNamespace(
        QApplication=_Dummy, QSystemTrayIcon=_TrayIcon, QMenu=_Dummy, QMessageBox=MagicMock())
    sys.modules["PyQt6.QtGui"] = SimpleNamespace(
        QIcon=_Dummy, QPixmap=_Dummy, QPainter=_Dummy, QColor=_Dummy)
    sys.modules["PyQt6.QtCore"] = SimpleNamespace(
        QTimer=_Dummy, QSize=_Dummy, pyqtSignal=lambda *a: MagicMock())

from mnemostroma.tools.tray_pyqt import DaemonTrayApp
from mnemostroma.tools import tray_pyqt as tray


def _wait_until(predicate, timeout=0.9):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


@pytest.fixture
def manager_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "tunnel_urls").mkdir()
    (home / "tunnel_config.json").write_text(json.dumps(
        {"provider": "serveo", "subdomain": "alice", "port": 8769}))
    lock = InstanceLock(home / "tunnel.lock")
    monkeypatch.setattr(manager, "MNEMO_DIR", home)
    monkeypatch.setattr(manager, "TUNNEL_CONFIG_PATH", home / "tunnel_config.json")
    monkeypatch.setattr(manager, "TUNNEL_URLS_DIR", home / "tunnel_urls")
    monkeypatch.setattr(manager, "_STATE_PID_FILE", home / "serveo_tunnel.pid")
    monkeypatch.setattr(manager, "_TUNNEL_LOCK", lock)
    return SimpleNamespace(
        home=home, lock_path=home / "tunnel.lock",
        state_pid=home / "serveo_tunnel.pid",
        url_dir=home / "tunnel_urls",
        config=home / "tunnel_config.json")


async def test_second_manager_refused_until_holder_killed(manager_home, monkeypatch, capsys):
    src = Path(manager.__file__).resolve().parents[3]
    ready = manager_home.home / "holder.ready"
    child_code = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from mnemostroma.core.instance_lock import InstanceLock\n"
        "from mnemostroma.integration.tunnel.state import write_pid_record\n"
        "lock = InstanceLock(Path(sys.argv[1])); assert lock.acquire()\n"
        "sleeper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "write_pid_record(Path(sys.argv[2]), sleeper.pid)\n"
        "Path(sys.argv[3]).write_text(str(sleeper.pid))\n"
        "time.sleep(30)\n"
    )
    env = dict(os.environ, PYTHONPATH=str(src))
    err_file = open(manager_home.home / "holder.err", "wb")
    holder = subprocess.Popen(
        [sys.executable, "-c", child_code, str(manager_home.lock_path),
         str(manager_home.state_pid), str(ready)],
        env=env, stdout=subprocess.DEVNULL, stderr=err_file)
    sleeper_pid = None
    try:
        ok = _wait_until(lambda: ready.exists(), timeout=3.0)
        assert ok, f"holder child did not become ready: {err_file.tell()} bytes of stderr"
        sleeper_pid = int(ready.read_text().strip())
        before = manager_home.state_pid.read_bytes()

        provider_calls = []

        async def fake_provider(provider=None):
            provider_calls.append(provider)

        monkeypatch.setattr(manager, "_run_provider", fake_provider)
        with pytest.raises(SystemExit) as exc:
            await manager.run()
        assert exc.value.code == 1
        assert f"PID {holder.pid}" in capsys.readouterr().out
        assert provider_calls == []
        assert manager_home.state_pid.read_bytes() == before
        assert _pid_alive(sleeper_pid)

        os.kill(holder.pid, signal.SIGKILL)
        holder.wait(timeout=5)
        assert _wait_until(lambda: not _pid_alive(holder.pid) or holder.poll() is not None)

        await manager.run()
        assert provider_calls == [None]
        assert InstanceLock(manager_home.lock_path).holder() is None
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5)
        if sleeper_pid:
            try:
                os.kill(sleeper_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("error,word", [
    (TimeoutError("no url"), "Failed to start tunnel"),
    (RuntimeError("no ssh"), "SSH not available")])
async def test_serveo_start_failure_exits_1_and_releases_lock(
        manager_home, monkeypatch, capsys, error, word):
    monkeypatch.setattr(manager, "get_or_create_tunnel_token", lambda: "tok")
    monkeypatch.setattr(manager, "_get_or_ask_subdomain", lambda: "alice")
    monkeypatch.setattr(manager, "_claim_adapter_port", lambda: None)
    spawned = []
    monkeypatch.setattr(manager, "_spawn_adapter_proc",
                        lambda *a: spawned.append(a))

    def fail_start(self, timeout=15.0):
        raise error

    monkeypatch.setattr(ServeoTunnelManager, "start", fail_start)
    with pytest.raises(SystemExit) as exc:
        await manager.run(provider="serveo")
    assert exc.value.code == 1
    assert word in capsys.readouterr().out
    assert spawned == []
    probe = InstanceLock(manager_home.lock_path)
    assert probe.acquire()
    probe.release()


async def test_serveo_adapter_pid_recorded_then_removed(manager_home, monkeypatch):
    monkeypatch.setattr(manager, "get_or_create_tunnel_token", lambda: "tok")
    monkeypatch.setattr(manager, "_get_or_ask_subdomain", lambda: "alice")
    monkeypatch.setattr(manager, "_claim_adapter_port", lambda: None)
    monkeypatch.setattr(manager, "_open_adapter_log", lambda: io.StringIO())
    monkeypatch.setattr(manager, "_print_connection_guide", lambda url, token: None)
    monkeypatch.setattr(ServeoTunnelManager, "start",
                        lambda self, timeout=15.0: "https://alice.serveo.net")
    monkeypatch.setattr(ServeoTunnelManager, "stop", lambda self: None)

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

    class FakeAdapter:
        pid = sleeper.pid

        def terminate(self):
            sleeper.terminate()

        def kill(self):
            sleeper.kill()

        async def wait(self):
            return await asyncio.to_thread(sleeper.wait)

    seen = {}

    async def fake_spawn(url, log_file):
        return FakeAdapter()

    async def fake_supervise(url, log_file, stop_event, proc, **_):
        await asyncio.sleep(0)
        seen["pid_file"] = manager_home.state_pid.read_text().strip()
        return proc

    async def fake_ping(tunnel_mgr, stop_event):
        seen["ping"] = "running"
        try:
            await stop_event.wait()
        finally:
            seen["ping"] = "ended"

    monkeypatch.setattr(manager, "_spawn_adapter_proc", fake_spawn)
    monkeypatch.setattr(manager, "_supervise_adapter", fake_supervise)
    monkeypatch.setattr(manager, "_keep_serveo_alive", fake_ping)
    try:
        await manager.run(provider="serveo")
        assert seen["ping"] == "ended"
        assert seen["pid_file"] == str(sleeper.pid)
        assert not manager_home.state_pid.exists()
        assert _wait_until(lambda: sleeper.poll() is not None)
        assert (manager_home.url_dir / "user-alice.txt").read_text().strip() == \
            "https://alice.serveo.net"
        probe = InstanceLock(manager_home.lock_path)
        assert probe.acquire()
        probe.release()
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)


FAKE_SYSTEMCTL = '''#!{python}
import json, os, sys
from pathlib import Path
log = Path(os.environ["FAKE_SYSTEMCTL_LOG"])
state = Path(os.environ["FAKE_SYSTEMCTL_STATE"])
enabled = Path(os.environ["FAKE_SYSTEMCTL_ENABLED"])
args = sys.argv[1:]
with log.open("a") as f:
    f.write(json.dumps(args) + "\\n")
verbs = ("is-active", "is-enabled", "restart", "start", "stop", "enable")
verb = next((a for a in args if a in verbs), "")
unit = args[-1] if args else ""
fail_file = Path(os.environ["FAKE_SYSTEMCTL_FAIL"])
if fail_file.exists() and verb in fail_file.read_text().split():
    sys.exit(1)
if verb == "is-active":
    active = state.read_text().strip() == "active"
    print("active" if active else "inactive")
    sys.exit(0 if active else 3)
if verb == "is-enabled":
    sys.exit(0 if enabled.read_text().strip() == "1" else 1)
if verb in ("restart", "start"):
    state.write_text("active")
    url_file = os.environ.get("FAKE_URL_FILE")
    if url_file:
        Path(url_file).parent.mkdir(parents=True, exist_ok=True)
        Path(url_file).write_text("https://alice.serveo.net")
elif verb == "stop" and unit == "mnemostroma-tunnel":
    state.write_text("inactive")
sys.exit(0)
'''


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    url_dir = home / "tunnel_urls"
    url_dir.mkdir(parents=True)
    config = home / "tunnel_config.json"
    config.write_text(json.dumps(
        {"provider": "serveo", "subdomain": "alice", "port": 8769}))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    script = fake_bin / "systemctl"
    script.write_text(FAKE_SYSTEMCTL.format(python=sys.executable))
    script.chmod(0o755)
    log = tmp_path / "systemctl.log"
    unit_state = tmp_path / "unit.state"
    unit_state.write_text("inactive")
    enabled = tmp_path / "enabled"
    enabled.write_text("1")
    fail = tmp_path / "fail"
    url_file = url_dir / "user-alice.txt"

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_SYSTEMCTL_LOG", str(log))
    monkeypatch.setenv("FAKE_SYSTEMCTL_STATE", str(unit_state))
    monkeypatch.setenv("FAKE_SYSTEMCTL_ENABLED", str(enabled))
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", str(fail))
    monkeypatch.setenv("FAKE_URL_FILE", str(url_file))

    monkeypatch.setattr(commands, "_MNEMO_DIR", home)
    monkeypatch.setattr(manager, "MNEMO_DIR", home)
    monkeypatch.setattr(manager, "TUNNEL_CONFIG_PATH", config)
    monkeypatch.setattr(manager, "TUNNEL_URLS_DIR", url_dir)
    monkeypatch.setattr(manager, "_STATE_PID_FILE", home / "serveo_tunnel.pid")
    monkeypatch.setattr(manager, "_TUNNEL_LOCK", InstanceLock(home / "tunnel.lock"))
    monkeypatch.setattr(manager, "_print_connection_guide", lambda url, token: None)
    monkeypatch.setattr(state, "_BASE", home)
    monkeypatch.setattr(state, "_PID_FILE", home / "serveo_tunnel.pid")
    monkeypatch.setattr(state, "_URL_FILE", home / "tunnel_url")
    monkeypatch.setattr(state, "_URLS_DIR", url_dir)
    monkeypatch.setattr(state, "own_tunnel_processes", lambda: [])
    monkeypatch.setattr(state, "foreign_port_holder", lambda port: False)
    monkeypatch.setattr(
        "mnemostroma.integration.tunnel.token.get_or_create_tunnel_token",
        lambda: "tok")

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines() if line]

    def mutating_unit_calls():
        verbs = ("start", "stop", "restart")
        return [(v, a[-1]) for a in calls()
                for v in verbs if v in a and a[-1] == "mnemostroma-tunnel"]

    return SimpleNamespace(
        home=home, url_dir=url_dir, url_file=url_file, config=config,
        log=log, state_file=unit_state, enabled=enabled, fail=fail,
        calls=calls, mutating_unit_calls=mutating_unit_calls)


def _hold_lock(home):
    lock = InstanceLock(home / "tunnel.lock")
    assert lock.acquire()
    return lock


def _run_tunnel(args):
    try:
        commands._cmd_tunnel(args)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1
    return 0


def test_start_already_running_background_and_foreground(cli_env, capsys):
    cli_env.url_file.write_text("https://old.serveo.net")
    before = cli_env.url_file.read_bytes()
    lock = _hold_lock(cli_env.home)
    try:
        assert _run_tunnel(["start"]) == 0
        out = capsys.readouterr().out
        assert "already running" in out and str(os.getpid()) in out
        assert _run_tunnel(["start", "--foreground"]) == 1
        assert "already running" in capsys.readouterr().out
        # Bare `tunnel` means start.
        assert _run_tunnel([]) == 0
        assert "already running" in capsys.readouterr().out
    finally:
        lock.release()
    assert cli_env.calls() == []
    assert cli_env.url_file.read_bytes() == before


def test_start_removes_stale_url_before_background_child(cli_env, monkeypatch, capsys):
    cli_env.enabled.write_text("0")
    cli_env.url_file.write_text("https://old.serveo.net")
    spawned = []
    real_popen = subprocess.Popen

    class FakeChild:
        def __init__(self, cmd, **kwargs):
            spawned.append((cmd, cli_env.url_file.exists()))
            self._proc = real_popen(
                [sys.executable, "-c", "import sys; sys.exit(3)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def poll(self):
            return self._proc.poll()

        @property
        def returncode(self):
            return self._proc.returncode

    shim = SimpleNamespace(run=subprocess.run, Popen=FakeChild,
                           CompletedProcess=subprocess.CompletedProcess,
                           TimeoutExpired=subprocess.TimeoutExpired,
                           DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE)
    monkeypatch.setattr(commands, "subprocess", shim)
    assert _run_tunnel(["start"]) == 1
    out = capsys.readouterr().out
    assert "https://old.serveo.net" not in out
    assert spawned and spawned[0][1] is False
    assert not cli_env.url_file.exists()
    assert spawned[0][0][-3:] == ["tunnel", "start", "--foreground"] or \
        spawned[0][0][-4:-1] == ["tunnel", "start", "--foreground"]


def test_restart_active_unit_only_restarts(cli_env, capsys):
    cli_env.state_file.write_text("active")
    assert _run_tunnel(["restart"]) == 0
    assert "restarted via systemd" in capsys.readouterr().out
    assert cli_env.mutating_unit_calls() == [("restart", "mnemostroma-tunnel")]


def test_restart_inactive_unit_stop_then_start(cli_env, capsys):
    cli_env.state_file.write_text("inactive")
    assert _run_tunnel(["restart"]) == 0
    assert "started via systemd" in capsys.readouterr().out
    verbs = [a for a in cli_env.calls() if "stop" in a or "start" in a]
    assert verbs, cli_env.calls()
    first_stop = next(i for i, a in enumerate(verbs) if "stop" in a)
    first_start = next(i for i, a in enumerate(verbs) if "start" in a)
    assert first_stop < first_start
    assert cli_env.mutating_unit_calls() == [("start", "mnemostroma-tunnel")]
    assert cli_env.url_file.read_text().strip() == "https://alice.serveo.net"


def test_restart_failing_systemctl_exits_1(cli_env, capsys):
    cli_env.state_file.write_text("active")
    cli_env.fail.write_text("restart")
    assert _run_tunnel(["restart"]) == 1
    assert "Failed to restart" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["--help"], ["start", "--help"], ["restart", "--help"]])
def test_tunnel_help_only(cli_env, monkeypatch, capsys, args):
    popen = MagicMock()
    monkeypatch.setattr(commands.subprocess, "Popen", popen)
    before = cli_env.config.read_bytes()
    assert _run_tunnel(args) == 0
    assert "usage:" in capsys.readouterr().out
    assert cli_env.calls() == [] and not popen.called
    assert cli_env.config.read_bytes() == before


@pytest.mark.parametrize("args", [
    ["bogus"], ["start", "--bogus"], ["start", "extra"],
    ["--provider", "bogus", "start"], ["restart", "--nope"]])
def test_tunnel_unknown_args_exit_2_before_side_effects(cli_env, monkeypatch, capsys, args):
    popen = MagicMock()
    monkeypatch.setattr(commands.subprocess, "Popen", popen)
    before = cli_env.config.read_bytes()
    assert _run_tunnel(args) == 2
    capsys.readouterr()
    assert cli_env.calls() == [] and not popen.called
    assert cli_env.config.read_bytes() == before


@pytest.mark.parametrize("bad", [
    "Alice", "-alice", "alice-", "a_b", "a b", "a..b", "a" * 64, ""])
def test_bad_subdomain_refused(cli_env, capsys, bad):
    before = cli_env.config.read_bytes()
    assert _run_tunnel(["start", f"--subdomain={bad}"]) == 2
    capsys.readouterr()
    assert cli_env.config.read_bytes() == before
    assert cli_env.calls() == []


def test_good_subdomain_validated_and_saved(cli_env, capsys):
    lock = _hold_lock(cli_env.home)
    try:
        assert _run_tunnel(["start", "--subdomain", "alice2", "--foreground"]) == 1
        out = capsys.readouterr().out
        assert "alice2" in out and "already running" in out
    finally:
        lock.release()
    assert json.loads(cli_env.config.read_text())["subdomain"] == "alice2"


@pytest.fixture
def sync_threads(monkeypatch):
    class SyncThread:
        def __init__(self, target=None, **kwargs):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(tray.threading, "Thread", SyncThread)
    monkeypatch.setattr(
        "mnemostroma.integration.tunnel.resolve.resolve_mnemostroma_executable",
        lambda: ["mnemo"])


def _tray_app():
    app = MagicMock()
    app._confirm = lambda question: True
    app._in_background = lambda *a: DaemonTrayApp._in_background(app, *a)
    return app


def _cli(monkeypatch, order, returncode=0):
    monkeypatch.setattr(
        "mnemostroma.integration.tunnel.resolve.resolve_mnemostroma_executable",
        lambda: ["mnemo"])
    monkeypatch.setattr(tray.subprocess, "run", lambda cmd, **kw: (
        order.append(cmd), SimpleNamespace(returncode=returncode))[1])


def _no_kills(monkeypatch):
    for name in ("force_kill_tunnel", "kill_orphan_tunnel_processes"):
        monkeypatch.setattr(tray, name, MagicMock(side_effect=AssertionError))


@pytest.mark.parametrize("returncode,ok", [(0, True), (1, False)])
@pytest.mark.parametrize("action,args", [
    ("restart", ["restart"]), ("stop", ["stop"]), ("start", ["start", "--background"])])
def test_tray_runs_the_cli_and_tells_the_result(sync_threads, monkeypatch, action, args, returncode, ok):
    order = []
    _cli(monkeypatch, order, returncode)
    _no_kills(monkeypatch)
    monkeypatch.setattr(tray, "_wait_for_adapter", lambda port: True)
    app = _tray_app()
    getattr(DaemonTrayApp, f"_on_tunnel_{action}")(app)
    assert order == [["mnemo", "tunnel", *args]]
    assert app.message.emit.call_args[0][2] is ok


def test_tray_start_without_an_adapter_is_a_failure(sync_threads, monkeypatch):
    _cli(monkeypatch, [])
    monkeypatch.setattr(tray, "_wait_for_adapter", lambda port: False)
    app = _tray_app()
    DaemonTrayApp._on_tunnel_start(app)
    title, text, ok = app.message.emit.call_args[0]
    assert "did not start" in text and ok is False


@pytest.mark.parametrize("returncode,expected", [(0, "is stopped"), (1, "may still be running")])
def test_tray_force_kill_runs_stop_first_and_reports(sync_threads, monkeypatch, returncode, expected):
    order = []
    _cli(monkeypatch, order, returncode)
    monkeypatch.setattr(tray, "force_kill_tunnel", lambda: order.append("force_kill"))
    monkeypatch.setattr(tray, "kill_orphan_tunnel_processes", lambda: order.append("orphans") or [111])
    app = _tray_app()
    DaemonTrayApp._on_tunnel_force_kill(app)
    assert order == [["mnemo", "tunnel", "stop"], "force_kill", "orphans"]
    assert expected in app.message.emit.call_args[0][1]


def test_tray_force_kill_stop_exception_is_honest(sync_threads, monkeypatch):
    order = []
    _cli(monkeypatch, order)
    monkeypatch.setattr(tray.subprocess, "run", MagicMock(side_effect=OSError("gone")))
    monkeypatch.setattr(tray, "force_kill_tunnel", lambda: order.append("force"))
    monkeypatch.setattr(tray, "kill_orphan_tunnel_processes", lambda: [])
    app = _tray_app()
    DaemonTrayApp._on_tunnel_force_kill(app)
    assert order == ["force"]
    assert "may still be running" in app.message.emit.call_args[0][1]


@pytest.mark.parametrize("action", ["_on_tunnel_force_kill", "_restart_daemon", "_clean_zombies"])
def test_tray_does_nothing_dangerous_without_a_yes(sync_threads, monkeypatch, action):
    order = []
    _cli(monkeypatch, order)
    _no_kills(monkeypatch)
    for name in ("restart_daemon_services", "run_emergency_cleanup"):
        monkeypatch.setattr(f"mnemostroma.tools.cleanup.{name}", MagicMock(side_effect=AssertionError))
    app = _tray_app()
    app._confirm = lambda question: False
    getattr(DaemonTrayApp, action)(app)
    assert order == []
    app.message.emit.assert_not_called()
