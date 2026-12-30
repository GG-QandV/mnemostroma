"""Cleanup may only touch Mnemostroma's own processes and only restore what was running."""
import os
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from mnemostroma.core.proc_match import is_mnemostroma_cmdline
from mnemostroma.tools import cleanup

SLEEPER = "import time\ntime.sleep(30)\n"

LINE = ["-m", "mnemostroma.integration.direct_line"]
OURS = {
    "daemon": ["-m", "mnemostroma", "run"],
    "adapter": ["-m", "mnemostroma.integration.mcp_stdio_adapter"],
    "script": ["mnemostroma/integration/mcp_stdio_adapter.py"],
    "console": ["bin/mnemostroma", "run"],
}
FOREIGN = {
    "context-manager": ["context-manager/mcp/server.js"],
    "perplexity": ["perplexity-mcp"],
    "mentions-module": ["editor.py", "-m mnemostroma run", "mcp_stdio_adapter", "bin/mnemostroma"],
    "tray": ["-m", "mnemostroma.tools.tray_pyqt"],
    "tray-verb": ["-m", "mnemostroma", "tray"],
}


@pytest.fixture
def spawn(tmp_path):
    files = [
        "mnemostroma/__init__.py", "mnemostroma/__main__.py",
        "mnemostroma/integration/__init__.py", "mnemostroma/integration/mcp_stdio_adapter.py",
        "mnemostroma/integration/direct_line.py", "mnemostroma/tools/__init__.py", "mnemostroma/tools/tray_pyqt.py",
        "bin/mnemostroma", "context-manager/mcp/server.js", "perplexity-mcp", "editor.py",
    ]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("" if name.endswith("__init__.py") else SLEEPER)
    children = []

    def _spawn(args, home=None):
        env = dict(os.environ, PYTHONPATH=str(tmp_path))
        if home:
            env["HOME"] = str(home)
        child = subprocess.Popen([sys.executable, *args], cwd=tmp_path, env=env)
        children.append(child)
        return child

    yield _spawn
    for child in children:
        child.kill()
        child.wait()


class FakeSystemctl:
    """Stands in for subprocess.run; knows which units are active."""

    def __init__(self, active=(), fail_start=(), silent=False):
        self.active, self.fail_start, self.silent = set(active), set(fail_start), silent
        self.calls = []

    def __call__(self, cmd, **kw):
        verb, unit = cmd[2], cmd[3]
        self.calls.append((verb, unit))
        code, out = 0, ""
        if verb == "is-active":
            out = "" if self.silent else ("active" if unit in self.active else "inactive")
            code = 0 if out == "active" else 3
        elif verb == "start" and unit in self.fail_start:
            code = 1
        return SimpleNamespace(returncode=code, stdout=out, stderr="boom" if code else "")

    def units(self, verb):
        return [u for v, u in self.calls if v == verb]


def _run(monkeypatch, children, systemctl, **kw):
    """emergency_cleanup() that can see only our own child processes."""
    def fake_iter(attrs=None):
        for child in children:
            proc = psutil.Process(child.pid)
            proc.info = proc.as_dict(["pid", "cmdline", "name"])
            yield proc

    monkeypatch.setattr(psutil, "process_iter", fake_iter)
    monkeypatch.setattr(cleanup.subprocess, "run", systemctl)
    monkeypatch.setattr(cleanup.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cleanup.sys, "platform", "linux")
    return cleanup.emergency_cleanup(**kw)


def test_only_our_processes_of_our_home_are_killed(spawn, monkeypatch, tmp_path):
    ours = {name: spawn(args) for name, args in OURS.items()}
    spared = {name: spawn(args) for name, args in FOREIGN.items()}
    spared["direct line"] = spawn(LINE)  # Claude Code is connected through it meanwhile
    spared["other-home"] = spawn(OURS["daemon"], home=tmp_path / "other")

    _run(monkeypatch, [*ours.values(), *spared.values()], FakeSystemctl(), restart_services=False)

    assert [n for n, c in ours.items() if c.poll() is None] == []
    assert [n for n, c in spared.items() if c.poll() is not None] == []


def test_ancestor_is_never_killed(spawn, monkeypatch):
    parent = spawn(OURS["daemon"])
    monkeypatch.setattr(psutil.Process, "parents", lambda self: [psutil.Process(parent.pid)])

    _run(monkeypatch, [parent], FakeSystemctl(), restart_services=False)

    assert parent.poll() is None


@pytest.mark.parametrize("cmd, expected", [
    (["/usr/bin/python3.12", "-u", "-X", "dev", "-m", "mnemostroma.watchdog"], True),
    (["mnemostroma.exe", "run"], True),
    (["pythonw.exe", "C:\\app\\mnemostroma\\integration\\http_proxy.py"], True),
    (["python3", "tool.py", "-m", "mnemostroma"], False),
    (["python3", "-c", "x", "-m", "mnemostroma"], False),
    (["vim", "bin/mnemostroma"], False),
    (["mnemostroma", "tray"], False),
])
def test_argv_shapes(cmd, expected):
    assert is_mnemostroma_cmdline(cmd) is expected


def test_only_units_that_were_active_come_back(monkeypatch, capsys):
    ctl = FakeSystemctl(active=["mnemostroma-daemon.service", "mnemostroma-ui.service"])

    assert _run(monkeypatch, [], ctl) is True

    assert ctl.units("start") == ["mnemostroma-daemon.service", "mnemostroma-ui.service"]
    assert "mnemostroma-ui.service" not in ctl.units("stop")  # may host the caller
    verbs = [v for v, _ in ctl.calls]
    assert verbs.index("stop") > max(i for i, v in enumerate(verbs) if v == "is-active")
    assert "restarted successfully" in capsys.readouterr().out


def test_nothing_running_means_nothing_started(monkeypatch, capsys):
    ctl = FakeSystemctl()

    _run(monkeypatch, [], ctl)

    assert ctl.units("start") == []
    assert "restarted successfully" not in capsys.readouterr().out


def test_failed_start_is_reported(monkeypatch, capsys):
    unit = "mnemostroma-daemon.service"
    ctl = FakeSystemctl(active=[unit], fail_start=[unit])

    assert _run(monkeypatch, [], ctl) is False

    out = capsys.readouterr().out
    assert f"Failed to start service {unit}" in out and "boom" in out
    assert "restarted successfully" not in out


def test_unreadable_unit_state_is_not_success(monkeypatch, capsys):
    ctl = FakeSystemctl(silent=True)

    assert _run(monkeypatch, [], ctl) is False

    assert ctl.units("start") == []
    assert "Cannot read the state" in capsys.readouterr().out


def test_failed_stop_is_reported(monkeypatch, capsys):
    monkeypatch.setattr(cleanup.sys, "platform", "linux")
    monkeypatch.setattr(
        cleanup.subprocess, "run",
        lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="denied"),
    )

    assert cleanup.stop_services() is False
    assert "denied" in capsys.readouterr().out


def test_full_cli_cleanup_spares_adapters_of_another_home(monkeypatch):
    from mnemostroma.cli import commands

    killed = []
    cmd = ["python3", "-m", "mnemostroma.integration.mcp_stdio_adapter"]
    procs = [
        SimpleNamespace(info={"cmdline": cmd}, home=home, kill=lambda home=home: killed.append(home))
        for home in ("ours", "other")
    ]
    monkeypatch.setattr(commands, "_find_mnemo_processes", lambda: [SimpleNamespace(
        pid=1, create_time=lambda: 0)])
    monkeypatch.setattr(commands, "_stop_processes", lambda procs: [])
    monkeypatch.setattr(commands, "_is_active_socket", lambda pid: False)
    monkeypatch.setattr(commands.psutil, "process_iter", lambda attrs=None: procs)
    monkeypatch.setattr(commands, "uses_our_home", lambda p: p.home == "ours")

    commands._cmd_cleanup(["--silent", "--full"])

    assert killed == ["ours"]


@pytest.mark.parametrize(("code", "ok"), [(0, True), (1, False)])
def test_tray_cleanup_runs_outside_the_tray_unit(monkeypatch, code, ok):
    """Stopping the daemon may stop the unit of the tray, and everything inside it."""
    calls = []
    monkeypatch.setattr(cleanup.sys, "platform", "linux")
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cleanup, "emergency_cleanup", lambda *a: pytest.fail("ran in the tray"))
    monkeypatch.setattr(cleanup.subprocess, "run", lambda cmd, **kw: (
        calls.append(cmd), SimpleNamespace(returncode=code, stderr=""))[1])
    assert cleanup.run_emergency_cleanup() is ok
    assert calls[0][:2] == ["systemd-run", "--user"]
    assert calls[0][-2:] == ["-m", "mnemostroma.tools.cleanup"]
    assert not is_mnemostroma_cmdline(calls[0])  # the cleanup must not kill its own launcher


def test_tray_cleanup_without_systemd_runs_in_place(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(cleanup, "emergency_cleanup", lambda restart: restart)
    assert cleanup.run_emergency_cleanup() is True


def test_failed_daemon_restart_is_reported(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cleanup.sys, "platform", "linux")
    for code in (0, 1):
        monkeypatch.setattr(cleanup.subprocess, "run", lambda cmd, code=code, **kw: SimpleNamespace(returncode=code))
        assert cleanup.restart_daemon_services() is (code == 0)
