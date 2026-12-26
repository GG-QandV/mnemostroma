"""Serveo for users without a domain: a changed address and the advice on a permanent one."""
import asyncio
import shlex
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from mnemostroma.integration.tunnel import manager
from mnemostroma.integration.tunnel.providers import serveo

OLD, NEW = "https://old.serveousercontent.com", "https://new.serveousercontent.com"


class _Proc:
    """An adapter that runs until it is stopped."""
    pid = 4242

    def __init__(self):
        self.returncode, self._gone = None, asyncio.Event()

    async def wait(self):
        await self._gone.wait()
        return self.returncode

    def terminate(self):
        self.returncode = 0
        self._gone.set()

    kill = terminate


async def _supervise(monkeypatch, tmp_path, addresses):
    """Addresses the tunnel reports, one per check -> (addresses of new adapters, saved ones, first adapter)."""
    monkeypatch.setattr(manager, "_STATE_PID_FILE", tmp_path / "pid")
    monkeypatch.setattr(manager, "ADAPTER_HEALTHCHECK_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(manager, "_adapter_log_path", lambda: tmp_path / "adapter.log")
    spawned, saved, stop, first = [], [], asyncio.Event(), _Proc()
    reports = iter(addresses)

    async def spawn(url, _log):
        spawned.append(url)
        return _Proc()

    async def healthy(_timeout):
        return True

    def current():
        value = next(reports, stop)
        if value is stop:
            stop.set()
            return None
        return value

    monkeypatch.setattr(manager, "_spawn_adapter_proc", spawn)
    monkeypatch.setattr(manager, "_adapter_port_healthy", healthy)
    await asyncio.wait_for(manager._supervise_adapter(
        OLD, None, stop, first, current_url=current, on_new_url=saved.append), timeout=5)
    return spawned, saved, first


@pytest.mark.asyncio
async def test_new_address_restarts_the_adapter_once(monkeypatch, tmp_path):
    spawned, saved, first = await _supervise(monkeypatch, tmp_path, [OLD, None, NEW, NEW, NEW])
    assert spawned == saved == [NEW]
    assert first.returncode == 0


@pytest.mark.asyncio
async def test_reconnect_with_the_same_address_changes_nothing(monkeypatch, tmp_path):
    spawned, saved, first = await _supervise(monkeypatch, tmp_path, [OLD, None, None, OLD])
    assert spawned == saved == []
    assert first.returncode is None


@pytest.mark.parametrize("url, name, advised", [
    (OLD, None, True),
    (OLD, "alice", True),  # the name is not registered: Serveo gave another one
    ("https://alice.serveousercontent.com", "alice", False),
    ("https://alice.serveo.net", "alice", False),
    ("https://alice2.serveo.net", "alice", True),
    ("https://abc.trycloudflare.com", None, False),
    ("https://memory.example", None, False),
])
def test_advice_only_for_a_temporary_address(monkeypatch, url, name, advised):
    monkeypatch.setattr(manager, "_load_tunnel_config", lambda: {"subdomain": name})
    assert ("console.serveo.net" in manager._serveo_notice(url)) is advised


# What Serveo printed on 2026-12-26; its ssh connection stays open after the last line.
_SSH = """
import pathlib, sys, time
runs = pathlib.Path(sys.argv[1]); n = len(runs.read_text()) if runs.exists() else 0
runs.write_text("x" * (n + 1))
print(f"Forwarding HTTP traffic from https://a{n}.serveousercontent.com", flush=True)
if n == 0:
    time.sleep(0.3)
    print(f"Port forwarding for a{n}.serveousercontent.com expired: anonymous tunnels last 10 minutes.", flush=True)
    print("Add your SSH key to a free account to keep tunnels open: https://console.serveo.net/ssh/keys", flush=True)
time.sleep(30)
"""


# The name was in use: no address, and ssh waits on.
_SSH_REFUSED = """
import pathlib, sys, time
runs = pathlib.Path(sys.argv[1]); n = len(runs.read_text()) if runs.exists() else 0
runs.write_text("x" * (n + 1))
if n == 0:
    print("Warning: remote port forwarding failed for listen port 80", flush=True)
else:
    print("Forwarding HTTP traffic from https://alice.serveousercontent.com", flush=True)
time.sleep(30)
"""


def test_refused_name_is_asked_for_again(monkeypatch, tmp_path):
    script, runs = tmp_path / "ssh.py", tmp_path / "runs"
    script.write_text(_SSH_REFUSED)
    command = shlex.join([sys.executable, str(script), str(runs)])
    monkeypatch.setattr(serveo.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(serveo, "check_ssh_available", lambda: "ssh")
    for build in ("_best_cmd", "build_ssh_cmd", "build_autossh_cmd"):  # the retry uses port 443
        monkeypatch.setattr(serveo, build, lambda *a, **k: command)
    tunnel = serveo.ServeoTunnelManager(subdomain="alice")
    try:
        assert tunnel.start(timeout=10) == "https://alice.serveousercontent.com"
    finally:
        tunnel.stop()


def test_only_the_key_made_for_serveo_is_offered(monkeypatch, tmp_path):
    monkeypatch.setattr(serveo.Path, "home", lambda: tmp_path)
    assert "Identit" not in serveo.build_ssh_cmd()  # without it ssh decides, as before
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh/id_serveo").touch()
    for command in (serveo.build_ssh_cmd(), serveo.build_autossh_cmd()):
        args = serveo._build_cmd_args(command)
        assert "IdentitiesOnly=yes" in args and "IdentityFile=~/.ssh/id_serveo" in args


def test_expired_tunnel_connects_again(monkeypatch, tmp_path):
    script, runs = tmp_path / "ssh.py", tmp_path / "runs"
    script.write_text(_SSH)
    monkeypatch.setattr(serveo.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(serveo, "check_ssh_available", lambda: "ssh")
    monkeypatch.setattr(serveo, "_best_cmd", lambda *a, **k: shlex.join([sys.executable, str(script), str(runs)]))
    tunnel = serveo.ServeoTunnelManager()
    try:
        assert tunnel.start(timeout=10) == "https://a0.serveousercontent.com"
        deadline = time.monotonic() + 10
        while tunnel.public_url != "https://a1.serveousercontent.com" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert tunnel.public_url == "https://a1.serveousercontent.com"
        assert (tmp_path / ".mnemostroma/tunnel_url").read_text() == tunnel.public_url
    finally:
        tunnel.stop()


@pytest.mark.parametrize("line, expired", [
    ("Port forwarding for a.serveousercontent.com expired: anonymous tunnels last 10 minutes.", True),
    ("Forwarding HTTP traffic from https://expired.serveousercontent.com", False),
    ("GET /?q=Port forwarding for x expired", False),
])
def test_only_the_expiry_notice_ends_the_connection(line, expired):
    assert serveo.is_expired(line) is expired


# ── An idle tunnel ───────────────────────────────────────────────────────────

@pytest.fixture
def web():
    """A server whose (status, body) the test chooses; remembers the requests."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            server.seen.append((self.path, self.headers.get("serveo-skip-browser-warning")))
            self.send_response(server.reply[0])
            self.end_headers()
            self.wfile.write(server.reply[1])

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.url = [], f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("status, body, answer", [
    (200, b'{"status":"ok","mcpConfirmed":true}', True),
    (200, b"<h1>Serveo Browser Warning</h1>", False),
    (502, b"Bad Gateway", False),
    (302, b"", False),
    (429, b"", None),
])
def test_what_the_address_answers(web, status, body, answer):
    web.reply = (status, body)
    assert manager._serveo_answer(web.url) is answer
    assert web.seen == [("/health", "true")]


def test_no_network_says_nothing_about_the_address():
    assert manager._serveo_answer("http://127.0.0.1:9") is None


class _Tunnel:
    public_url = OLD

    def __init__(self):
        self.reconnects = 0

    def reconnect(self):
        self.reconnects += 1


async def _ping(monkeypatch, answers, tunnel=None, adapter_up=True):
    """Run the pinger through `answers` -> (tunnel, delays before each check, checks made)."""
    monkeypatch.setattr(manager, "SERVEO_PING_INTERVAL_SEC", 0.03)
    monkeypatch.setattr(manager, "SERVEO_PING_RETRY_SEC", 0.01)
    tunnel, stop, left, delays = tunnel or _Tunnel(), asyncio.Event(), list(answers), []
    real_wait = asyncio.wait_for

    async def wait_for(aw, timeout):
        delays.append(timeout)
        if len(delays) > len(answers):
            stop.set()
        return await real_wait(aw, timeout)

    async def healthy(_timeout):
        return adapter_up

    monkeypatch.setattr(manager.asyncio, "wait_for", wait_for)
    monkeypatch.setattr(manager, "_adapter_port_healthy", healthy)
    monkeypatch.setattr(manager, "_serveo_answer", lambda url: left.pop(0))
    await real_wait(manager._keep_serveo_alive(tunnel, stop), 5)
    return tunnel, delays, len(answers) - len(left)


@pytest.mark.asyncio
@pytest.mark.parametrize("answers, reconnects", [
    ([True, True, True], 0),
    ([False, True, False], 0),        # one bad answer is not enough
    ([False, False], 1),
    ([False, False, False], 1),       # the count starts again
    ([False, False, False, False], 2),
    ([None, None, None, None], 0),    # no network
    ([False, None, False], 0),
])
async def test_only_a_dead_address_is_connected_again(monkeypatch, answers, reconnects):
    tunnel, _, checks = await _ping(monkeypatch, answers)
    assert (tunnel.reconnects, checks) == (reconnects, len(answers))


@pytest.mark.asyncio
async def test_checks_are_rare_while_all_is_well_and_frequent_after_a_failure(monkeypatch):
    _, delays, _ = await _ping(monkeypatch, [True, False, True])
    assert delays == [0.03, 0.03, 0.01, 0.03]


@pytest.mark.asyncio
async def test_no_ping_without_an_address_or_adapter(monkeypatch):
    waiting = _Tunnel()
    waiting.public_url = None
    assert (await _ping(monkeypatch, [False, False], waiting))[2] == 0
    monkeypatch.undo()
    assert (await _ping(monkeypatch, [False, False], adapter_up=False))[2] == 0


def test_the_ping_comes_well_before_the_hour():
    assert manager.SERVEO_PING_INTERVAL_SEC <= 30 * 60


def test_reconnect_brings_the_tunnel_back(monkeypatch, tmp_path):
    script, runs = tmp_path / "ssh.py", tmp_path / "runs"
    script.write_text(_SSH.replace("if n == 0:", "if False:"))
    monkeypatch.setattr(serveo.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(serveo, "check_ssh_available", lambda: "ssh")
    monkeypatch.setattr(serveo, "_best_cmd", lambda *a, **k: shlex.join([sys.executable, str(script), str(runs)]))
    tunnel = serveo.ServeoTunnelManager()
    try:
        tunnel.start(timeout=10)
        tunnel.reconnect()
        deadline = time.monotonic() + 10
        while tunnel.public_url != "https://a1.serveousercontent.com" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert tunnel.public_url == "https://a1.serveousercontent.com"
    finally:
        tunnel.stop()
    tunnel.reconnect()  # nothing to drop any more
