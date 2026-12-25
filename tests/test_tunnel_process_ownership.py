# SPDX-License-Identifier: FSL-1.1-MIT
"""Регрессия: рестарт туннеля Mnemostroma не должен убивать чужие туннели.

Инцидент 2026-10-25 17:12: ``kill_orphan_tunnel_processes()`` матчил процессы
по одному имени ``cloudflared`` и погасил ``cloudflared-other.service``
(туннель ACP-A2A шлюза). Тесты фиксируют ownership-фильтр:
свой бинарь ``~/.mnemostroma/bin/cloudflared`` — убиваем,
чужой cloudflared (systemd, другой сервис) — не трогаем.
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import mnemostroma.integration.tunnel.state as state
from mnemostroma.integration.tunnel import manager


@pytest.fixture(autouse=True)
def sandbox_base(monkeypatch, tmp_path):
    mnemo_dir = tmp_path / ".mnemostroma"
    (mnemo_dir / "bin").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state, "_BASE", mnemo_dir)
    monkeypatch.setattr(state, "_URL_FILE", mnemo_dir / "tunnel_url")
    monkeypatch.setattr(state, "_PID_FILE", mnemo_dir / "serveo_tunnel.pid")
    yield mnemo_dir


class _FakeProc:
    def __init__(self, pid: int, name: str, cmdline: list[str], exe: str | None):
        self.pid = pid
        self.info = {"pid": pid, "name": name, "cmdline": cmdline, "exe": exe}
        self.terminated = False
        self.killed = False

    def environ(self):
        return {"HOME": str(Path.home())}

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def _patch_iter(monkeypatch, procs):
    monkeypatch.setattr(state.psutil, "process_iter", lambda attrs: iter(procs))


# ── Юнит: ownership-фильтр ───────────────────────────────────────────────────

def test_foreign_cloudflared_not_matched(monkeypatch, tmp_path):
    """cloudflared of another service (other-gw) is not ours and is not killed."""
    foreign = _FakeProc(
        pid=999001,
        name="cloudflared",
        cmdline=[
            "/home/user/.local/bin/cloudflared", "tunnel",
            "--config", "/home/user/.cloudflared/config.yml", "--no-autoupdate",
            "run", "other-gw",
        ],
        exe="/home/user/.local/bin/cloudflared",
    )
    assert state._is_own_tunnel_process(
        "cloudflared", " ".join(foreign.info["cmdline"]).lower(),
        foreign.info["exe"], foreign.pid,
    ) is False


def test_own_cloudflared_matched(monkeypatch, sandbox_base):
    """Наш cloudflared (~/.mnemostroma/bin/cloudflared) — убиваем."""
    own_exe = sandbox_base / "bin" / "cloudflared"
    own_exe.write_text("#!/bin/sh\n")
    assert state._is_own_tunnel_process(
        "cloudflared",
        f"{own_exe} tunnel --url http://localhost:8769".lower(),
        str(own_exe),
        999002,
    ) is True


def test_plain_ssh_not_matched(monkeypatch):
    """Любой посторонний ssh больше не считается туннелем Mnemostroma."""
    assert state._is_own_tunnel_process(
        "ssh", "ssh user@host -p 22", "/usr/bin/ssh", 999003,
    ) is False


def test_kill_orphan_skips_foreign_kills_own(monkeypatch, sandbox_base):
    """Смешанный скан: чужой жив, свой погашен."""
    own_exe = sandbox_base / "bin" / "cloudflared"
    own_exe.write_text("#!/bin/sh\n")

    foreign = _FakeProc(
        999004,
        "cloudflared",
        ["cloudflared", "tunnel", "run", "other-gw"],
        "/home/user/.local/bin/cloudflared",
    )
    own = _FakeProc(999005, "cloudflared",
                    [str(own_exe), "tunnel", "--url", "http://localhost:8769"],
                    str(own_exe))
    _patch_iter(monkeypatch, [foreign, own])

    killed = state.kill_orphan_tunnel_processes()

    assert killed == [999005]
    assert own.terminated is True
    assert foreign.terminated is False


# ── Юнит: kill по PID-файлу ──────────────────────────────────────────────────

def test_save_and_clear_cloudflared_pid(sandbox_base):
    state.save_cloudflared_pid(4242)
    assert state._read_pid_file(state.cloudflared_pid_file()) == 4242
    state.save_cloudflared_pid(None)
    assert not state.cloudflared_pid_file().exists()


def test_kill_own_cloudflared_without_pidfile(sandbox_base):
    assert state.kill_own_cloudflared() is False


def test_external_cloudflared_ignores_foreign_process(monkeypatch, sandbox_base):
    """Чужой cloudflared в системе не делает туннель «внешним» для Mnemostroma."""
    monkeypatch.setattr(manager.subprocess, "run",
                        lambda *a, **k: MagicMock(returncode=3))
    assert manager._external_cloudflared_active() is False


def test_external_cloudflared_detects_systemd(monkeypatch, sandbox_base):
    monkeypatch.setattr(manager.subprocess, "run",
                        lambda *a, **k: MagicMock(returncode=0))
    assert manager._external_cloudflared_active() is True


def test_external_cloudflared_detects_own_pidfile(monkeypatch, sandbox_base):
    monkeypatch.setattr(manager.subprocess, "run",
                        lambda *a, **k: MagicMock(returncode=3))
    pid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]).pid
    state.save_cloudflared_pid(pid)
    try:
        assert manager._external_cloudflared_active() is True
    finally:
        os.kill(pid, 9)


# ── E2E: реальные процессы с именем cloudflared ──────────────────────────────

def _spawn_fake_cloudflared(binary_dir: Path) -> subprocess.Popen:
    """A copy of bash named cloudflared → comm == 'cloudflared'.

    Not /bin/sleep: a multi-call coreutils copy with another name exits at once.
    """
    binary = binary_dir / "cloudflared"
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy("/bin/bash", binary)
    binary.chmod(0o755)
    return subprocess.Popen([str(binary), "-c", "read _"], stdin=subprocess.PIPE)


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-процессы")
def test_e2e_orphan_hunt_kills_only_own(sandbox_base, tmp_path):
    foreign = _spawn_fake_cloudflared(tmp_path / "foreign")
    own = _spawn_fake_cloudflared(sandbox_base / "bin")
    try:
        time.sleep(0.2)
        killed = state.kill_orphan_tunnel_processes()

        assert own.pid in killed
        assert _wait_dead(own.pid)
        assert foreign.pid not in killed
        assert foreign.poll() is None, "чужой cloudflared не должен быть убит"
    finally:
        for proc in (own, foreign):
            if proc.poll() is None:
                proc.kill()
            proc.stdin.close()
            proc.wait()


def test_process_that_only_mentions_the_adapter_survives(monkeypatch):
    """An agent or grep that mentions the adapter in its arguments is not the adapter."""
    module = "mnemostroma.integration.mcp_oauth_adapter"
    bystanders = [
        _FakeProc(1001, "opencode", ["opencode", "run", f"write tests for {module}"], None),
        _FakeProc(1002, "python3", ["python3", "tool.py", "--about", "mcp_oauth_adapter"], None),
        _FakeProc(1003, "vim", ["vim", "src/mnemostroma/integration/mcp_oauth_adapter.py"], None),
    ]
    foreign_home = _FakeProc(1004, "python3", ["python3", "-m", module], None)
    foreign_home.environ = lambda: {"HOME": "/tmp/stand"}
    own = _FakeProc(1005, "python3", ["/venv/bin/python3", "-m", module, "--port", "8769"], None)
    _patch_iter(monkeypatch, [*bystanders, foreign_home, own])

    assert state.kill_orphan_tunnel_processes() == [1005]
    assert not any(p.terminated for p in [*bystanders, foreign_home])
