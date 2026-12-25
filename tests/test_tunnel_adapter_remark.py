"""K2.2: respawn адаптера перемаркирует pid-файл (2026-11-11).

Без этого pid-файл указывает на мёртвый pid после первого respawn,
и первый же read_snapshot() через _cleanup_stale_files сносит
pid-файл И flat-URL → трей показывает DEAD при живом туннеле.
"""

import asyncio

import pytest


class _FakeProc:
    _next_pid = 424200

    def __init__(self):
        type(self)._next_pid += 1
        self.pid = type(self)._next_pid
        self.returncode = 1

    async def wait(self):
        await asyncio.sleep(0)
        return self.returncode

    def kill(self):
        pass

    def terminate(self):
        pass


@pytest.mark.asyncio
async def test_supervise_respawn_marks_last_pid(monkeypatch, tmp_path):
    from mnemostroma.integration.tunnel import manager as M

    monkeypatch.setattr(M, "_STATE_PID_FILE", tmp_path / "serveo_tunnel.pid")

    async def fake_spawn(public_url, log_file):
        return _FakeProc()

    monkeypatch.setattr(M, "_spawn_adapter_proc", fake_spawn)

    async def fake_healthy(timeout):
        return True

    monkeypatch.setattr(M, "_adapter_port_healthy", fake_healthy)

    initial = _FakeProc()
    stop_event = asyncio.Event()
    await M._supervise_adapter("https://example.invalid", None, stop_event, initial)

    pid_file = tmp_path / "serveo_tunnel.pid"
    assert pid_file.exists()
    # 5 respawn до капа (ADAPTER_RESPAWN_MAX) + ни одного снятия метки:
    # файл содержит pid ПОСЛЕДНЕГО спавна, а не начального и не пуст.
    assert int(pid_file.read_text(encoding="utf-8").strip()) == _FakeProc._next_pid
    assert int(pid_file.read_text(encoding="utf-8").strip()) != initial.pid
