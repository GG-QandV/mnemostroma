# SPDX-License-Identifier: FSL-1.1-MIT
"""Tunnel code signals only its own processes and reports the true state."""

import asyncio
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

import mnemostroma.integration.mcp_oauth_adapter  # noqa: F401  # must load before a test replaces Popen
from mnemostroma.cli import commands
from mnemostroma.integration.tunnel import manager, state, token
from mnemostroma.integration.tunnel.providers import cloudflare, serveo

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX processes")
LOGIN = "mnemo-0123abcd@serveo.net"


@pytest.fixture(autouse=True)
def sandbox(monkeypatch, tmp_path):
    base = tmp_path / ".mnemostroma"
    (base / "tunnel_urls").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    for module, names in (
        (state, {"_BASE": base, "_URL_FILE": base / "tunnel_url",
                 "_PID_FILE": base / "serveo_tunnel.pid", "_URLS_DIR": base / "tunnel_urls"}),
        (manager, {"MNEMO_DIR": base, "TUNNEL_URLS_DIR": base / "tunnel_urls",
                   "TUNNEL_CONFIG_PATH": base / "tunnel_config.json",
                   "_STATE_PID_FILE": base / "serveo_tunnel.pid"}),
        (commands, {"_MNEMO_DIR": base}),
        (token, {"TUNNEL_TOKEN_PATH": base / "tunnel_token"}),
        (cloudflare, {"LOG_PATH": base / "cloudflared.log", "STOP_TIMEOUT_SEC": 0.3}),
    ):
        for name, value in names.items():
            monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(state, "tunnel_unit_active", lambda: False)
    return base


@pytest.fixture
def children():
    started = []

    def run(argv, **kwargs):
        proc = subprocess.Popen(argv, **kwargs)
        started.append(proc)
        time.sleep(0.2)
        return proc

    yield run
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]


def _fake_adapter(tmp_path, children, port):
    script = tmp_path / "mnemostroma" / "integration" / "mcp_oauth_adapter.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "import socket, sys, time\n"
        "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[2]))); s.listen()\n"
        "print('up', flush=True); time.sleep(30)\n")
    proc = children([sys.executable, str(script), "--port", str(port)], stdout=subprocess.PIPE)
    assert proc.stdout.readline() == b"up\n"
    return proc


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── T-02 ──────────────────────────────────────────────────────────────────────

@posix
def test_foreign_listener_is_reported_not_killed(monkeypatch):
    signals = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(pid))
    monkeypatch.setattr(psutil.Process, "send_signal", lambda self, sig: signals.append(self.pid))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with pytest.raises(state.PortBusyError):
            state.free_port_or_raise(port)
        assert state.foreign_port_holder(port) is True
    assert signals == []


@posix
def test_own_adapter_is_stopped_and_frees_the_port(tmp_path, children):
    port = _free_port()
    adapter = _fake_adapter(tmp_path, children, port)
    state.free_port_or_raise(port)
    assert not psutil.pid_exists(adapter.pid)  # psutil has already reaped it


# ── T-04 ──────────────────────────────────────────────────────────────────────

@posix
@pytest.mark.parametrize("name,kill", [
    ("serveo_tunnel.pid", state.force_kill_tunnel),
    ("cloudflared.pid", state.kill_own_cloudflared),
])
def test_reused_pid_is_not_killed(sandbox, children, name, kill):
    stranger = children(SLEEP)
    (sandbox / name).write_text(str(stranger.pid))  # old bare-pid format
    kill()
    time.sleep(0.2)
    assert stranger.poll() is None
    assert not (sandbox / name).exists()


@posix
def test_record_with_other_start_time_is_not_trusted(sandbox, children):
    proc = children(SLEEP)
    path = sandbox / "cloudflared.pid"
    state.write_pid_record(path, proc.pid)
    assert state.recorded_process(path, lambda p: False).pid == proc.pid
    state._start_file(path).write_text(f"{proc.pid} 1000.0")
    assert state.recorded_process(path, lambda p: True) is None


# ── T-05 ──────────────────────────────────────────────────────────────────────

def test_old_url_without_a_process_is_dead(sandbox):
    (sandbox / "tunnel_urls" / "user-x.txt").write_text("https://dead.serveo.net")
    assert state.read_snapshot() == (state.TunnelState.DEAD, None, None)
    assert state.known_tunnel_hosts() == {"dead.serveo.net"}


@posix
def test_own_adapter_without_record_is_active(sandbox, tmp_path, children):
    adapter = _fake_adapter(tmp_path, children, _free_port())
    (sandbox / "tunnel_urls" / "user-x.txt").write_text("https://live.serveo.net")
    assert state.read_snapshot() == (state.TunnelState.ACTIVE, "https://live.serveo.net", adapter.pid)


# ── T-06 / T-14 ───────────────────────────────────────────────────────────────

class _Proc:
    def __init__(self, pid, argv, home):
        self.pid, self._argv, self._home = pid, argv, home
        self.terminated = False

    def cmdline(self):
        return self._argv

    def environ(self):
        return {"HOME": str(self._home)}

    def children(self, recursive=False):
        return []

    def is_running(self):
        return not self.terminated

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


def test_stop_signals_only_our_processes(monkeypatch, tmp_path):
    ours = [
        _Proc(1, ["/v/python3", "-m", "mnemostroma", "tunnel", "start", "--foreground"], tmp_path),
        _Proc(2, ["/usr/bin/ssh", "-R", "80:localhost:8769", LOGIN], tmp_path),
    ]
    others = [
        _Proc(3, ["ssh", "user@serveo.net"], tmp_path),
        _Proc(4, ["python3", "-c", "x", "run mnemostroma tunnel start --foreground"], tmp_path),
        _Proc(5, ["claude", "how does ssh serveo.net work"], tmp_path),
        _Proc(6, ours[0].cmdline(), "/tmp/another-home"),
        _Proc(7, ours[1].cmdline(), "/tmp/another-home"),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: iter(ours + others))
    monkeypatch.setattr(sys, "platform", "darwin")
    commands._cmd_tunnel(["stop"])
    assert [p.terminated for p in ours] == [True, True]
    assert [p.terminated for p in others] == [False] * len(others)


def test_our_ssh_is_recognised():
    cmd = serveo.build_ssh_cmd(8769, "abc")
    assert state._is_own_tunnel_process("ssh", cmd.lower(), "/usr/bin/ssh", 4242)


# ── T-07 / T-15 / T-16 ────────────────────────────────────────────────────────

class _Systemctl:
    def __init__(self, active, stops=True):
        self.active, self.stops, self.calls = active, stops, []

    def __call__(self, argv, **kwargs):
        args = tuple(argv[2:])
        self.calls.append(args)
        if args[0] == "stop" and args[1] == "mnemostroma-tunnel" and self.stops:
            self.active = False
        code = 1 if args[0] == "is-enabled" else 0
        return subprocess.CompletedProcess(argv, code, stdout="")


@pytest.fixture
def systemd(monkeypatch):
    def install(**kwargs):
        fake = _Systemctl(**kwargs)
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr("shutil.which", lambda name: "/bin/systemctl")
        monkeypatch.setattr(subprocess, "run", fake)
        monkeypatch.setattr(state, "tunnel_unit_active", lambda: fake.active)
        monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: iter(()))
        return fake
    return install


def test_stop_stops_active_unit_that_is_not_enabled(systemd):
    fake = systemd(active=True)
    commands._cmd_tunnel(["stop"])
    assert ("stop", "mnemostroma-tunnel") in fake.calls
    assert ("stop", "mnemostroma-tunnel-keepalive.timer") in fake.calls


def test_stop_that_systemd_ignores_fails(systemd, capsys):
    systemd(active=True, stops=False)
    with pytest.raises(SystemExit) as exit_info:
        commands._cmd_tunnel(["stop"])
    assert exit_info.value.code == 1
    assert "✓ Tunnel stopped." not in capsys.readouterr().out


def test_status_of_inactive_unit_is_stopped(systemd, capsys, monkeypatch):
    fake = systemd(active=False)
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 3, stdout="inactive\n"))
    commands._cmd_tunnel(["status"])
    assert "Tunnel: stopped" in capsys.readouterr().out
    assert fake.active is False


def test_background_start_keeps_provider(monkeypatch, sandbox, capsys):
    launched = []

    class Child:
        returncode = None

        def __init__(self, cmd, **kwargs):
            launched.append(cmd)
            (sandbox / "tunnel_urls" / "user-anonymous.txt").write_text("https://q.trycloudflare.com")

        def poll(self):
            return None

    (sandbox / "tunnel_config.json").write_text('{"provider": "serveo", "subdomain": "me"}')
    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setattr(state, "foreign_port_holder", lambda port: False)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "platform", "darwin")
    commands._cmd_tunnel(["start", "--provider", "cloudflare"])
    assert launched[0][-2:] == ["--provider", "cloudflare"]
    assert "https://q.trycloudflare.com" in capsys.readouterr().out


# ── T-01 / T-18 ───────────────────────────────────────────────────────────────

def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@posix
def test_token_and_old_copies_are_private(sandbox):
    old = sandbox / "tunnel_tokens" / "user-a.txt"
    old.parent.mkdir()
    old.write_text("dummy")
    old.chmod(0o644)
    previous = os.umask(0)
    try:
        token.get_or_create_tunnel_token()
    finally:
        os.umask(previous)
    assert _mode(sandbox / "tunnel_token") == 0o600
    assert _mode(old) == 0o600


@pytest.mark.asyncio
async def test_adapter_env_does_not_force_debug(monkeypatch):
    seen = {}

    async def fake_exec(*argv, **kwargs):
        seen.update(kwargs)

    monkeypatch.delenv("MNEMOSTROMA_DEBUG", raising=False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await manager._spawn_adapter_proc("https://x.invalid", None)
    assert seen.get("env", os.environ).get("MNEMOSTROMA_DEBUG") is None


@posix
def test_adapter_log_is_private_and_rotated_under_an_open_handle(sandbox):
    path = sandbox / "adapter.log"
    with state.open_private_log(path) as log:
        log.write("x" * 100)
        log.flush()
        state.rotate_log(path, limit=10)
        log.write("new")
    assert path.read_text() == "new"
    assert (sandbox / "adapter.log.1").read_text() == "x" * 100
    assert _mode(path) == _mode(sandbox / "adapter.log.1") == 0o600


# ── T-13 ──────────────────────────────────────────────────────────────────────

def test_serveo_alternates_ports_and_keeps_the_working_one(monkeypatch):
    ports = []
    manager_ = serveo.ServeoTunnelManager(subdomain="a")

    class Ssh:
        pid = os.getpid()

        def __init__(self, argv, **kwargs):
            ports.append(443 if "-p" in argv else 22)
            self.stdout = iter(["https://ok.serveo.net\n"] if "-p" in argv else [])
            if len(ports) == 4:
                manager_._stop_event.set()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(serveo, "_BACKOFF", [0])
    monkeypatch.setattr(serveo, "check_autossh_available", lambda: None)
    monkeypatch.setattr(subprocess, "Popen", Ssh)
    manager_._tunnel_loop(manager_.resolver.resolve())
    assert ports == [22, 443, 443, 443]


# ── T-03 ──────────────────────────────────────────────────────────────────────

def _fake_cloudflared(monkeypatch, sandbox, body):
    binary = sandbox / "cloudflared"
    binary.write_text(f"#!{sys.executable}\nimport signal, sys, time, pathlib\n{body}")
    binary.chmod(0o755)
    monkeypatch.setattr(cloudflare, "CLOUDFLARED", binary)


@posix
@pytest.mark.asyncio
async def test_cloudflared_output_is_drained_after_the_url(monkeypatch, sandbox):
    done = sandbox / "wrote_all"
    _fake_cloudflared(monkeypatch, sandbox,
                      "print('https://a-b.trycloudflare.com', flush=True)\n"
                      "for i in range(20000): print('x' * 80)\n"
                      f"sys.stdout.flush(); pathlib.Path({str(done)!r}).touch(); time.sleep(30)\n")
    proc, url = await cloudflare.start_tunnel()
    try:
        for _ in range(80):
            if done.exists():
                break
            await asyncio.sleep(0.05)
        assert done.exists()
        assert (sandbox / "cloudflared.log").stat().st_size > 0
    finally:
        await cloudflare.stop_tunnel(proc)


@posix
@pytest.mark.asyncio
async def test_cloudflared_without_url_is_killed(monkeypatch, sandbox):
    _fake_cloudflared(monkeypatch, sandbox,
                      "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)\n")

    async def no_url(proc, timeout=30):
        await asyncio.sleep(0.3)
        raise TimeoutError

    monkeypatch.setattr(cloudflare, "_wait_for_url", no_url)
    pids = []
    with pytest.raises(TimeoutError):
        await cloudflare.start_tunnel(on_spawn=pids.append)
    assert not psutil.pid_exists(pids[0])


@posix
@pytest.mark.asyncio
async def test_dead_cloudflared_is_restarted_and_all_is_stopped(monkeypatch, sandbox):
    urls, procs, stops = [], [], []

    async def start(port=0, on_spawn=None):
        life = "0.3" if not procs else "30"
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", f"import time; time.sleep({life})")
        procs.append(proc)
        on_spawn(proc.pid)
        return proc, f"https://n{len(procs)}.trycloudflare.com"

    async def spawn_adapter(url, log):
        urls.append(url)
        if len(urls) == 2:
            asyncio.get_running_loop().call_later(0.2, os.kill, os.getpid(), signal.SIGINT)
        adapter = await asyncio.create_subprocess_exec(*SLEEP)
        stops.append(adapter)
        return adapter

    monkeypatch.setattr(cloudflare, "start_tunnel", start)
    monkeypatch.setattr(manager, "_spawn_adapter_proc", spawn_adapter)
    monkeypatch.setattr(manager, "_claim_adapter_port", lambda: None)
    try:
        await asyncio.wait_for(manager._run_cloudflare({}), timeout=10)
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGINT)
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
    assert urls == ["https://n1.trycloudflare.com", "https://n2.trycloudflare.com"]
    assert all(p.returncode is not None for p in procs + stops)
    assert not (sandbox / "cloudflared.pid").exists()


# ── T-17 / T-23 ───────────────────────────────────────────────────────────────

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "src" / "mnemostroma" / "service_templates" / "linux"


def test_keepalive_uses_a_real_systemd_condition():
    name = "mnemostroma-tunnel-keepalive.service"
    text = (UNITS / name).read_text()
    copy = ROOT / "scripts" / "linux" / name
    assert not copy.exists() or text == copy.read_text()
    assert "ExecCondition=/usr/bin/env systemctl --user is-active --quiet" in text
    assert "ConditionUnitState" not in text
    assert not (UNITS / "mnemostroma-serveo.service").exists()
