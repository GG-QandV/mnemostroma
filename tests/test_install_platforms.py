"""Installation and local channel on Windows and macOS, checked on any system.

Windows calls are replaced by stand-ins that accept only what the real ones accept.
"""
import asyncio
import os
import plistlib
import re
import signal
import socket
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import httpx
import psutil
import pytest

from mnemostroma import autostart, ipc_channel, ipc_server, watchdog
from mnemostroma.cli import commands
from mnemostroma.core import lifecycle, proc_match
from mnemostroma.integration import common, http_proxy
from mnemostroma.tools import cleanup

ROOT = Path(__file__).resolve().parents[1]


# ── Dependencies and documents ────────────────────────────────────────

def test_dependencies_have_the_upper_bounds_we_need():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert "tokenizers>=0.15,<1" in project["dependencies"]  # 1.0 removed enable_truncation()
    assert project["requires-python"] == ">=3.12,<3.15"


def test_intel_macs_get_the_last_sentencepiece_with_wheels():
    from packaging.requirements import Requirement
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    found = [r for r in map(Requirement, project["dependencies"]) if r.name == "sentencepiece"]
    for machine, platform, newest in (("x86_64", "darwin", "0.2.2"), ("arm64", "darwin", "0.2.3"),
                                      ("AMD64", "win32", "0.2.3"), ("x86_64", "linux", "0.2.3")):
        where = {"sys_platform": platform, "platform_machine": machine}
        [r] = [r for r in found if r.marker.evaluate(where)]
        assert [v for v in ("0.2.0", "0.2.1", "0.2.2", "0.2.3", "0.3.0") if v in r.specifier][-1] == newest
        assert "0.2.0" not in r.specifier  # no wheels for Python 3.13 and newer


def test_installed_tokenizers_has_what_the_engines_call():
    from tokenizers import Tokenizer
    for name in ("enable_truncation", "encode", "encode_batch"):
        assert hasattr(Tokenizer, name), name


@pytest.mark.parametrize("name", ["README.md", "src/mnemostroma/integration/README_mnemostroma.md"])
def test_documented_pip_commands_do_not_put_extras_into_the_url(name):
    assert ".git[" not in (ROOT / name).read_text(encoding="utf-8")


def test_windows_launcher_reports_a_failure():
    text = (ROOT / "scripts" / "install-windows.bat").read_text(encoding="utf-8")
    after = text.split('-File "%TEMP%', 1)[1]
    assert after.index("%ERRORLEVEL% NEQ 0") < after.index("exit /b 1") < after.index("Done.")


def test_intel_macs_get_the_last_cryptography_with_wheels():
    from packaging.requirements import Requirement
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    for extra in ("sse", "all"):
        found = [r for r in map(Requirement, extras[extra]) if r.name == "cryptography"]
        for machine, platform, allowed in (("x86_64", "darwin", False), ("arm64", "darwin", True), ("x86_64", "linux", True)):
            env = {"sys_platform": platform, "platform_machine": machine}
            [active] = [r for r in found if r.marker.evaluate(env)]
            assert active.specifier.contains("51.0.1") is allowed
            assert active.specifier.contains("48.0.1")


def test_linux_installer_makes_a_config_before_it_starts_the_service():
    text = (ROOT / "scripts" / "install-daemon.sh").read_text(encoding="utf-8")
    steps = [text.index(f'bin/mnemostroma" {step}') for step in ("setup ||", "off\n", "service install ||", "on ||")]
    assert steps == sorted(steps)


@pytest.mark.parametrize("has, message", [
    (["dnf"], "Run: sudo dnf install -y git-core python3.14"),
    (["dnf", "python3.14"], "Run: sudo dnf install -y git-core"),
    (["python3.14"], "Run: sudo apt install -y git"),
])
def test_linux_installer_names_the_missing_package(tmp_path, has, message):
    for name in has:
        tool = tmp_path / name
        tool.write_text("#!/bin/sh\necho True\n")
        tool.chmod(0o755)
    run = subprocess.run(["/bin/bash", str(ROOT / "scripts" / "install-daemon.sh")], capture_output=True, text=True,
                         env={"PATH": str(tmp_path), "HOME": str(tmp_path)}, timeout=30)
    assert run.returncode == 1
    assert run.stdout.rstrip().splitlines()[-1].strip() == message
    assert not (tmp_path / ".mnemostroma").exists()


def test_readme_and_installer_name_the_same_packages_for_dnf():
    command = "sudo dnf install -y git-core python3.14"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.index(command) < readme.index("### Option A")
    assert command in (ROOT / "scripts" / "install-daemon.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize("found, start", [("/usr/bin/dnf", "sudo dnf install "), (None, "sudo apt install ")])
def test_tray_libraries_are_named_for_the_package_manager(monkeypatch, found, start):
    monkeypatch.setattr("shutil.which", lambda name: found if name == "dnf" else None)
    command = commands._tray_libs_command()
    assert command.startswith(start) and command.split(start)[1] in (ROOT / "README.md").read_text(encoding="utf-8")


def test_windows_uninstaller_saves_first_and_tells_the_truth():
    text = (ROOT / "scripts" / "uninstall-windows.ps1").read_text(encoding="utf-8")
    assert text.index('mnemostroma.exe" off') < text.index("Stop-ScheduledTask") < text.index("Remove-Item $venvDir")
    assert "$manifest.tasks" not in text  # tasks of `service install` are not in the manifest
    assert text.index("if (Test-Path $venvDir) {\n        $failed = $true") > text.index("Remove-Item $venvDir")
    assert text.rstrip().endswith("if ($failed) { exit 1 }")


@pytest.mark.parametrize("script, lists", [("uninstall-windows.ps1", 1), ("install-windows.ps1", 2)])
def test_windows_scripts_know_every_task(script, lists):
    """2.7.0 left the task of a new service behind after the removal."""
    text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
    found = [re.findall(r'"([^"]+)"', names) for names in re.findall(r'asks\s*= @\(("Mnemostroma [^)]+)\)', text)]
    assert found == [[autostart._task(name) for name in autostart._SERVICES]] * lists


def test_windows_installer_stops_the_daemon_before_pip():
    text = (ROOT / "scripts" / "install-windows.ps1").read_text(encoding="utf-8")
    assert text.index("& $venvMnemo off") < text.index("-m venv --clear") < text.index("-m pip install")


# ── The local channel ─────────────────────────────────────────────────

@pytest.fixture
def pipes(monkeypatch, tmp_path):
    """win32 with a Proactor loop: a pipe is a Unix socket underneath."""
    path = str(tmp_path / "pipe")
    unix_server = asyncio.unix_events._UnixSelectorEventLoop.create_unix_server
    unix_client = asyncio.unix_events._UnixSelectorEventLoop.create_unix_connection
    loop_class = asyncio.unix_events._UnixSelectorEventLoop

    async def start_serving_pipe(self, protocol_factory, address):
        assert address == r"\\.\pipe\mnemostroma"
        return [await unix_server(self, protocol_factory, path)]

    async def create_pipe_connection(self, protocol_factory, address):
        assert address == r"\\.\pipe\mnemostroma"
        return await unix_client(self, protocol_factory, path)

    def missing(*args, **kwargs):
        raise AttributeError("no Unix sockets on Windows")

    monkeypatch.setattr(loop_class, "start_serving_pipe", start_serving_pipe, raising=False)
    monkeypatch.setattr(loop_class, "create_pipe_connection", create_pipe_connection, raising=False)
    monkeypatch.setattr(asyncio, "start_unix_server", missing)
    monkeypatch.setattr(asyncio, "open_unix_connection", missing)
    monkeypatch.setattr(sys, "platform", "win32")
    return path


async def _serving(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc_server, "_READY_FILE", tmp_path / "ready")

    async def dispatch(tool, args):
        return {"tool": tool, "size": len(args.get("text", ""))}

    server = ipc_server.IPCServer(SimpleNamespace(dispatch=dispatch))
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if (tmp_path / "ready").exists():
            return task, server
        if task.done():
            task.result()
        await asyncio.sleep(0.02)
    raise AssertionError("the server is not ready")


async def test_daemon_answers_over_a_windows_pipe(pipes, tmp_path, monkeypatch):
    task, server = await _serving(tmp_path, monkeypatch)
    try:
        assert server._tcp_token is None  # the pipe itself, not the TCP fallback
        big = "x" * 200_000  # over the default line limit of asyncio
        assert await common.safe_ipc_call("ctx_help", {"text": big}) == {"tool": "ctx_help", "size": 200_000}
        from mnemostroma.integration.mcp_stdio_adapter import _ipc_call
        assert (await _ipc_call("ctx_get", {}))["tool"] == "ctx_get"
        from mnemostroma.ipc_pool import _IPCConn
        conn = _IPCConn("unused")
        assert (await conn.call("ctx_recent", {}))["tool"] == "ctx_recent"
        await conn.close()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(OSError):
        await ipc_channel.open_channel("unused")


async def test_daemon_falls_back_to_tcp_when_the_pipe_is_taken(pipes, tmp_path, monkeypatch):
    async def taken(self, factory, address):
        raise PermissionError("pipe exists")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(asyncio.unix_events._UnixSelectorEventLoop, "start_serving_pipe", taken, raising=False)
    monkeypatch.setattr(ipc_server, "TCP_PORT", port)
    monkeypatch.setattr(common, "_IPC_TCP_PORT", port)
    task, server = await _serving(tmp_path, monkeypatch)
    try:
        assert server._tcp_token
        assert (await common.safe_ipc_call("ctx_help", {}))["tool"] == "ctx_help"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_channel_exists(monkeypatch, tmp_path):
    assert not ipc_channel.channel_exists(tmp_path / "daemon.sock")
    (tmp_path / "daemon.sock").touch()
    assert ipc_channel.channel_exists(tmp_path / "daemon.sock")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "listdir", lambda path: ["lsass", "mnemostroma"])
    assert ipc_channel.channel_exists(tmp_path / "none")
    monkeypatch.setattr(os, "listdir", lambda path: ["lsass"])
    assert not ipc_channel.channel_exists(tmp_path / "daemon.sock")


async def test_proxy_serves_without_a_file_descriptor(monkeypatch, tmp_path):
    """uvicorn turns `fd` into an AF_UNIX socket, which Windows Python does not have."""
    monkeypatch.setattr(http_proxy, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(http_proxy, "_PROXY_PID", tmp_path / "proxy.pid")
    monkeypatch.setattr(http_proxy, "_SOCKET", tmp_path / "daemon.sock")
    monkeypatch.setattr(socket, "fromfd", lambda *a: pytest.fail("fd is not portable"))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    task = asyncio.create_task(http_proxy.run(port))
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                assert not task.done(), task.exception()
                try:
                    reply = await client.get(f"http://127.0.0.1:{port}/health")
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
        assert reply.json()["mcpConfirmed"] is False  # it answers, and there is no daemon here
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# ── Processes ─────────────────────────────────────────────────────────

def test_watchdog_loads_without_sigkill(tmp_path):
    code = ("import signal\ndel signal.SIGKILL\nimport mnemostroma.watchdog as w\n"
            "assert w._SIGKILL == signal.SIGTERM")
    env = {**os.environ, "HOME": str(tmp_path)}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert watchdog._SIGKILL == signal.SIGKILL


def _process(pid, ppid):
    return SimpleNamespace(pid=pid, ppid=lambda: ppid, info={"cmdline": ["python.exe", "-m", "mnemostroma", "run"]})


def test_windows_venv_launcher_is_not_a_second_daemon(monkeypatch):
    table = [_process(10, 1), _process(11, 10), _process(20, 1)]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(table))
    monkeypatch.setattr(sys, "platform", "win32")
    assert [p.pid for p in proc_match.iter_daemon_processes()] == [11, 20]
    monkeypatch.setattr(sys, "platform", "linux")
    assert [p.pid for p in proc_match.iter_daemon_processes()] == [10, 11, 20]


def test_windows_home_is_userprofile(monkeypatch):
    proc = SimpleNamespace(environ=lambda: {"HOME": "/c/Users/x", "USERPROFILE": str(Path.home())})
    assert not proc_match.uses_our_home(proc)
    monkeypatch.setattr(sys, "platform", "win32")
    assert proc_match.uses_our_home(proc)


async def test_stop_file_stops_only_its_daemon(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".mnemostroma").mkdir()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(signal, "signal", lambda *a: None)

    async def daemon():
        lifecycle.register_signal_handlers(None)
        await asyncio.Event().wait()

    ready = tmp_path / ".mnemostroma" / "daemon.ready"
    ready.touch()
    task = asyncio.create_task(daemon())
    lifecycle.stop_file(os.getpid() + 1).touch()
    await asyncio.sleep(0.7)
    assert not task.done()
    lifecycle.stop_file(os.getpid()).touch()
    await asyncio.wait([task], timeout=3)
    assert task.cancelled()
    assert not ready.exists()
    assert not lifecycle.stop_file(os.getpid()).exists()


def test_windows_daemon_is_asked_before_it_is_killed(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "stop_file", lambda pid: tmp_path / f"stop.{pid}")
    monkeypatch.setattr(sys, "platform", "win32")
    killed = []
    polite, deaf = (SimpleNamespace(pid=n, terminate=lambda n=n: killed.append(n), kill=lambda: None) for n in (1, 2))

    def wait_procs(procs, timeout):
        if not killed:
            assert {p.name for p in tmp_path.iterdir()} == {"stop.1", "stop.2"}
            return [polite], [deaf]
        return procs, []

    monkeypatch.setattr(psutil, "wait_procs", wait_procs)
    commands._stop_processes([polite, deaf])
    assert killed == [2]
    assert not list(tmp_path.iterdir())


# ── Autostart ─────────────────────────────────────────────────────────

class FakeLaunchd:
    """print/bootstrap/bootout/kickstart with launchd's rules."""

    def __init__(self, refuse=0):
        self.loaded, self.calls, self.refuse = set(), [], refuse

    def __call__(self, *cmd, timeout=60):
        assert cmd[0] == "launchctl"
        verb, target = cmd[1], cmd[-1]
        name = Path(target).name.removesuffix(".plist")
        code = 0
        if verb == "bootstrap":
            assert cmd[2] == f"gui/{os.getuid()}" and Path(target).exists()
            if self.refuse:
                self.refuse, code = self.refuse - 1, 5
            else:
                self.loaded.add(name)
        else:
            assert target.startswith(f"gui/{os.getuid()}/")
            code = 0 if name in self.loaded else 113
            if verb == "bootout":
                self.loaded.discard(name)
        if verb != "print":
            self.calls.append((verb, name.removeprefix("com.mnemostroma.")))
        return subprocess.CompletedProcess(cmd, code, "", "error 5" if code else "")


@pytest.fixture
def mac(monkeypatch, tmp_path):
    launchd = FakeLaunchd()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(autostart, "_run", launchd)
    monkeypatch.setattr(autostart, "_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(autostart, "_MNEMO_DIR", tmp_path / ".mnemostroma")
    monkeypatch.setattr(autostart.time, "sleep", lambda s: None)
    return launchd


def test_macos_agents(mac, tmp_path):
    assert not autostart.installed()
    assert autostart.install() and autostart.installed()
    agents = {p.stem.rsplit(".", 1)[1]: plistlib.loads(p.read_bytes()) for p in autostart._AGENTS_DIR.iterdir()}
    assert set(agents) == {"daemon", "direct", "proxy", "watchdog"}
    # one argument per word: `-m "mnemostroma run"` is a module that does not exist
    assert agents["daemon"]["ProgramArguments"] == [sys.executable, "-m", "mnemostroma", "run"]
    for name, agent in agents.items():
        assert agent["Label"] == f"com.mnemostroma.{name}"
        assert agent["RunAtLoad"] is True
        assert agent["KeepAlive"] == {"SuccessfulExit": False}  # `off` must stay off
        assert agent["ExitTimeOut"] > commands._STOP_GRACE_SEC


def test_macos_start_and_stop(mac):
    autostart.install()
    mac.refuse = 2  # right after a bootout launchd refuses for a moment
    assert autostart.start()
    assert mac.loaded == {f"com.mnemostroma.{n}" for n in ("daemon", "direct", "proxy", "watchdog")}
    mac.calls.clear()
    assert autostart.start()
    assert mac.calls == [("kickstart", n) for n in ("daemon", "direct", "proxy", "watchdog")]
    mac.calls.clear()
    assert autostart.stop_helpers(("proxy", "direct")) and mac.calls == [("bootout", "watchdog")]
    mac.calls.clear()
    assert autostart.stop_helpers() and mac.calls == [("bootout", "proxy"), ("bootout", "direct")]
    assert autostart.stop_daemon() and not mac.loaded
    mac.refuse = 99
    assert not autostart.start()


def test_agent_modules_can_be_run():
    import importlib.util
    for module, *_ in autostart._SERVICES.values():
        assert importlib.util.find_spec(module), module
    assert proc_match.is_daemon_cmdline(["python3", "-m", *autostart._SERVICES["daemon"]])


def test_windows_tasks_script(monkeypatch):
    monkeypatch.setattr(autostart, "_MNEMO_DIR", Path("/Users/O'Neil/.mnemostroma"))
    monkeypatch.setattr(sys, "executable", r"C:\Users\O'Neil\venv\python.exe")
    script = autostart._register_script()
    names = re.findall(r"Register-ScheduledTask -TaskName '([^']+)'", script)
    assert names == ["Mnemostroma Daemon", "Mnemostroma Direct", "Mnemostroma Proxy", "Mnemostroma Watchdog"]
    assert "-RestartInterval (New-TimeSpan -Minutes 1)" in script  # less than a minute is refused
    argument = re.search(r"-Argument '((?:[^']|'')+)' -WorkingDirectory", script)[1].replace("''", "'")
    # cmd /s /c drops the first and the last quote and runs the rest as it is
    inner = re.fullmatch(r'/s /c "(.*)"', argument)[1]
    assert inner == (r'''set PYTHONUTF8=1&& "C:\Users\O'Neil\venv\python.exe" -m mnemostroma run'''
                     r''' >> "/Users/O'Neil/.mnemostroma/daemon.log" 2>&1''')


def test_windows_registration_failure_is_reported(monkeypatch, tmp_path, capsys):
    seen = {}

    def run(*cmd, timeout=60):
        seen["script"] = Path(cmd[-1]).read_bytes()
        return subprocess.CompletedProcess(cmd, 1, "", "Access is denied.")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(autostart, "_run", run)
    monkeypatch.setattr(autostart, "_MNEMO_DIR", tmp_path)
    assert not autostart.install()
    assert "Access is denied." in capsys.readouterr().out
    assert seen["script"].startswith(b"\xef\xbb\xbf") and not list(tmp_path.iterdir())


def test_windows_helpers_die_with_their_task(monkeypatch):
    ended, killed = [], []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(autostart, "_run", lambda *cmd, timeout=60: ended.append(cmd[-1]))
    table = [SimpleNamespace(info={"cmdline": ["python.exe", "-m", m]}, kill=lambda m=m: killed.append(m))
             for m in ("mnemostroma.watchdog", "mnemostroma.integration.http_proxy", "other")]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(table))
    monkeypatch.setattr(proc_match, "uses_our_home", lambda proc: True)
    assert autostart.stop_helpers()
    assert ended == ["Mnemostroma Watchdog", "Mnemostroma Proxy", "Mnemostroma Direct"]
    assert killed == ["mnemostroma.watchdog", "mnemostroma.integration.http_proxy"]


# ── Commands ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_off_stops_the_watchdog_first_and_the_daemon_cleanly(monkeypatch, platform, capsys):
    calls = []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(commands, "_systemd_units", lambda: [])
    monkeypatch.setattr(commands, "_read_pid", lambda: 77)
    monkeypatch.setattr(commands, "_remove_pid_safe", lambda pid: None)
    monkeypatch.setattr(commands.psutil, "Process", lambda pid: pid)
    monkeypatch.setattr(commands, "_is_our_daemon", lambda pid: "launchd" not in calls)
    monkeypatch.setattr(commands, "_stop_processes", lambda procs: calls.append("ask") or [])
    monkeypatch.setattr(autostart, "installed", lambda: True)
    monkeypatch.setattr(autostart, "stop_helpers", lambda kept=(): calls.append("helpers") or True)
    monkeypatch.setattr(autostart, "stop_daemon",
                        lambda: calls.append("launchd" if platform == "darwin" else "end task") or True)
    commands._cmd_off()
    assert "stopped" in capsys.readouterr().out
    if platform == "darwin":
        assert calls[:2] == ["helpers", "launchd"] and "ask" not in calls
    else:
        assert calls == ["helpers", "ask", "end task"]  # ending the task first would kill the daemon


def test_on_uses_the_installed_services(monkeypatch, tmp_path, capsys):
    ready = tmp_path / "ready"
    ready.touch()  # left by an earlier run
    monkeypatch.setattr(commands, "_READY_FILE", ready)
    for name in ("_check_environment_ready", "_ensure_manifest"):
        monkeypatch.setattr(commands, name, lambda *a: None)
    monkeypatch.setattr(commands, "_find_mnemo_processes", lambda: [])
    monkeypatch.setattr(commands, "_systemd_units", lambda: [])
    monkeypatch.setattr(commands.subprocess, "Popen", lambda *a, **k: pytest.fail("a second daemon"))
    monkeypatch.setattr(autostart, "installed", lambda: True)

    def start():
        assert not ready.exists()
        ready.touch()
        return True

    monkeypatch.setattr(autostart, "start", start)
    commands._cmd_on()
    assert "Daemon ready" in capsys.readouterr().out


@pytest.mark.parametrize("registered", [True, False])
def test_service_install_registers_and_starts(monkeypatch, registered):
    import platform
    calls = []
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(commands, "_cmd_off", lambda: calls.append("off"))
    monkeypatch.setattr(commands, "_cmd_on", lambda: calls.append("on"))
    monkeypatch.setattr(autostart, "install", lambda: calls.append("install") or registered)
    if registered:
        commands._cmd_service()
    else:
        with pytest.raises(SystemExit) as stop:
            commands._cmd_service()
        assert stop.value.code == 1
    assert calls == ["off", "install", "on"]


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_cleanup_uses_the_same_on_and_off(monkeypatch, platform):
    calls = []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(cleanup.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))
    monkeypatch.setattr(cleanup, "_systemctl", lambda *a, **k: pytest.fail("no systemd here"))
    monkeypatch.setattr(commands, "_cmd_off", lambda: calls.append("off"))

    def on():
        calls.append("on")
        raise SystemExit(1)

    monkeypatch.setattr(commands, "_cmd_on", on)
    assert cleanup.stop_services() is True
    assert cleanup.start_services() is False
    assert calls == ["off", "on"]


def test_redirected_windows_output_does_not_raise(tmp_path):
    code = ("import sys; sys.platform='win32'\nimport mnemostroma.__main__ as m\n"
            "m.dispatch = lambda args: print('\\u2713 ready')\nsys.argv=['mnemostroma','status']\nm.main()")
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONIOENCODING": "cp1252"}
    # subprocess constants of Windows are read on import
    code = "import subprocess; subprocess.CREATE_NO_WINDOW = subprocess.CREATE_NEW_PROCESS_GROUP = 0\n" + \
           "import mnemostroma.cli.commands\n" + code
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert b"? ready" in done.stdout


@pytest.mark.parametrize("fate", ["ready", "loads", "stops"])
def test_on_waits_for_a_daemon_that_is_starting_or_stopping(monkeypatch, tmp_path, capsys, fate):
    """`on` said "already running" about a daemon that was gone a second later."""
    ready, started, looks = tmp_path / "ready", [], []
    if fate == "ready":
        ready.touch()
    monkeypatch.setattr(commands, "_READY_FILE", ready)
    for name in ("_check_environment_ready", "_ensure_manifest"):
        monkeypatch.setattr(commands, name, lambda *a: None)
    monkeypatch.setattr(commands, "_find_mnemo_processes", lambda: [])
    monkeypatch.setattr(commands, "_cmd_cleanup", lambda args: True)
    monkeypatch.setattr(commands, "_read_pid", lambda: 77)
    monkeypatch.setattr(commands, "_get_uptime", lambda pid: "1m")
    monkeypatch.setattr(commands, "_systemd_units", lambda: ["unit"])
    monkeypatch.setattr(commands, "_start_units", started.append)

    def alive(pid):
        looks.append(pid)
        if fate == "loads" and len(looks) == 2:
            ready.touch()
        return fate != "stops" or len(looks) < 3

    monkeypatch.setattr(commands, "_is_our_daemon", alive)
    commands._cmd_on()
    assert started == ([["unit"]] if fate == "stops" else [])
    assert ("already running" in capsys.readouterr().out) == (fate != "stops")


async def test_a_stopping_daemon_is_not_ready(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ready = tmp_path / ".mnemostroma" / "daemon.ready"
    ready.parent.mkdir()
    ready.touch()
    monkeypatch.setattr(lifecycle, "_terminate_group_children", lambda: None)
    loop, handlers = asyncio.get_running_loop(), {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, handler: handlers.update({sig: handler}))

    async def daemon():
        lifecycle.register_signal_handlers(None)
        await asyncio.Event().wait()

    task = asyncio.create_task(daemon())
    await asyncio.sleep(0)
    assert ready.exists()
    handlers[signal.SIGTERM]()
    assert not ready.exists()
    await asyncio.wait([task], timeout=3)
