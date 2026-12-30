# SPDX-License-Identifier: FSL-1.1-MIT
"""Process lifecycle: spawn() lifetimes, IPC pool restart, Conductor stop,
foreign-HOME daemons, and the run-command hard exit."""
import asyncio
import contextlib
import gc
import json
import logging
import os
import subprocess
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from mnemostroma.cli import commands
from mnemostroma.conductor import Conductor
from mnemostroma.core.proc_match import uses_our_home
from mnemostroma.core.tasks import spawn
from mnemostroma.ipc_pool import IPCPool

ROOT = Path(__file__).resolve().parent.parent
TASKS_LOGGER = "mnemostroma.tasks"


# ── core.tasks.spawn ──────────────────────────────────────────────────────

async def test_spawn_keeps_strong_reference_until_done():
    # A bare local future: nothing outside the task's own frame holds it,
    # so only spawn()'s strong reference keeps the task reachable.
    fut_refs = []
    completed = []

    class Gate:
        def __await__(self):
            fut = asyncio.get_running_loop().create_future()
            fut_refs.append(weakref.ref(fut))
            yield from fut.__await__()

    async def work():
        await Gate()
        completed.append(1)

    task = spawn(work(), "gc_probe")
    ref = weakref.ref(task)
    await asyncio.sleep(0)
    await asyncio.sleep(0)  # task is now suspended on the gate, ready-queue let go
    del task
    gc.collect()
    assert ref() is not None, "spawned task was garbage-collected while pending"
    fut = fut_refs[0]()
    assert fut is not None
    fut.set_result(None)
    for _ in range(50):
        if completed:
            break
        await asyncio.sleep(0.01)
    assert completed == [1]


async def test_spawn_logs_failure(caplog):
    async def boom():
        raise RuntimeError("boom-marker")

    with caplog.at_level(logging.ERROR, logger=TASKS_LOGGER):
        task = spawn(boom(), "boom_task")
        with contextlib.suppress(RuntimeError):
            await task
        await asyncio.sleep(0.05)
    errors = [r for r in caplog.records if r.name == TASKS_LOGGER and r.levelno >= logging.ERROR]
    assert errors, "failed spawned task was not logged"
    assert "boom_task" in errors[0].getMessage()


async def test_spawn_silent_on_success(caplog):
    async def ok():
        return 42

    with caplog.at_level(logging.ERROR):
        task = spawn(ok(), "ok_task")
        assert await task == 42
        await asyncio.sleep(0.05)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_spawn_silent_on_cancellation(caplog):
    async def never():
        await asyncio.Event().wait()

    with caplog.at_level(logging.ERROR):
        task = spawn(never(), "cancel_task")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


# ── ipc_pool across a daemon restart ──────────────────────────────────────

class FakeIPCServer:
    def __init__(self, path):
        self.path = Path(path)
        self.requests = []
        self.connections = 0
        self._writers = []
        self._server = None

    async def start(self):
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.path))
        return self

    async def _handle(self, reader, writer):
        self.connections += 1
        self._writers.append(writer)
        try:
            while line := await reader.readline():
                req = json.loads(line)
                self.requests.append(req)
                resp = {"id": req.get("id"),
                        "result": {"seq": req["args"].get("seq"), "tool": req["tool"]}}
                writer.write(json.dumps(resp).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def stop(self):
        for w in self._writers:
            w.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self.path.unlink(missing_ok=True)


async def _wait_pool_idle_dead(pool):
    for _ in range(50):
        conns = list(getattr(pool._pool, "_queue", []))
        if conns and all(not c.alive for c in conns):
            return
        await asyncio.sleep(0.01)


async def test_ipc_pool_first_call_after_restart_on_every_connection(tmp_path):
    sock = tmp_path / "daemon.sock"
    server1 = await FakeIPCServer(sock).start()
    pool = IPCPool(str(sock), size=3)
    server2 = None
    try:
        await pool.start()
        assert await pool.call("echo", {"seq": 0}) == {"seq": 0, "tool": "echo"}
        await server1.stop()
        await _wait_pool_idle_dead(pool)
        server2 = await FakeIPCServer(sock).start()
        results = [await pool.call("echo", {"seq": i}) for i in (1, 2, 3)]
        assert [r["seq"] for r in results] == [1, 2, 3]
        assert [r["args"]["seq"] for r in server2.requests] == [1, 2, 3]
        assert server2.connections == 3  # one fresh connection per pooled slot, no churn
        assert [r["args"]["seq"] for r in server1.requests] == [0]
    finally:
        await pool.stop()
        await server1.stop()
        if server2 is not None:
            await server2.stop()


async def test_ipc_pool_down_raises_then_recovers(tmp_path):
    sock = tmp_path / "daemon.sock"
    server1 = await FakeIPCServer(sock).start()
    pool = IPCPool(str(sock), size=2)
    server2 = None
    try:
        await pool.start()
        assert (await pool.call("echo", {"seq": 0}))["seq"] == 0
        await server1.stop()
        await _wait_pool_idle_dead(pool)
        with pytest.raises(ConnectionError):
            await pool.call("echo", {"seq": 1})
        server2 = await FakeIPCServer(sock).start()
        assert (await pool.call("echo", {"seq": 2}))["seq"] == 2
        assert [r["args"]["seq"] for r in server2.requests] == [2]
    finally:
        await pool.stop()
        await server1.stop()
        if server2 is not None:
            await server2.stop()


# ── Conductor.stop ────────────────────────────────────────────────────────

async def test_conductor_stop_cancels_everything_before_persistence_and_twice():
    conductor = Conductor()
    never = asyncio.Event().wait
    server_tasks = [asyncio.create_task(never()) for _ in range(3)]
    loop_tasks = [asyncio.create_task(never()) for _ in range(2)]
    conductor._http_task, conductor._sse_task, conductor._http_read_task = server_tasks
    conductor._loops = loop_tasks
    all_tasks = server_tasks + loop_tasks

    stopped_at_persistence = []

    class Recorder:
        def __init__(self, record=False):
            self.calls = 0
            self._record = record

        async def stop(self):
            self.calls += 1
            if self._record:
                stopped_at_persistence.append([t.done() for t in all_tasks])

    persistence, dissolver, consolidation = Recorder(True), Recorder(), Recorder()
    conductor.ctx = SimpleNamespace(
        log_writer=None, step_logs={}, persistence=persistence,
        dissolver=dissolver, consolidation=consolidation, db=None,
    )
    await conductor.stop()
    assert all(t.done() for t in all_tasks)
    assert all(t.cancelled() for t in all_tasks)
    assert stopped_at_persistence == [[True] * len(all_tasks)], \
        "persistence was stopped before the background/server tasks were cancelled"
    await conductor.stop()
    assert persistence.calls == dissolver.calls == consolidation.calls == 1


async def test_dispatch_unknown_tool_raises_value_error():
    conductor = Conductor()
    conductor.ctx = SimpleNamespace()
    with pytest.raises(ValueError, match="Unknown tool"):
        await conductor.dispatch("no_such_tool_xyz", {})


# ── uses_our_home / foreign-HOME daemons ──────────────────────────────────

class FakeProc:
    def __init__(self, pid, env=None, denied=False):
        self.pid = pid
        self._env = env
        self._denied = denied
        self.killed = False

    def environ(self):
        if self._denied:
            raise psutil.AccessDenied(self.pid)
        return dict(self._env or {})

    def kill(self):
        self.killed = True


def test_uses_our_home_same_home():
    assert uses_our_home(FakeProc(1, {"HOME": str(Path.home())})) is True


def test_uses_our_home_other_home():
    assert uses_our_home(FakeProc(2, {"HOME": "/some/other/home"})) is False


def test_uses_our_home_access_denied_is_not_ours():
    assert uses_our_home(FakeProc(3, denied=True)) is False


def test_uses_our_home_no_home_env_is_ours():
    assert uses_our_home(FakeProc(4, {})) is True


def test_find_mnemo_processes_filters_other_home(monkeypatch):
    procs = [FakeProc(111, {"HOME": "/other/home"}),
             FakeProc(112, {"HOME": str(Path.home())})]
    monkeypatch.setattr(commands, "iter_daemon_processes", lambda **k: procs)
    assert [p.pid for p in commands._find_mnemo_processes()] == [112]


def test_ensure_pid_file_skips_other_home(tmp_path, monkeypatch):
    other = FakeProc(211, {"HOME": "/other/home"})
    monkeypatch.setattr(commands, "iter_daemon_processes", lambda **k: [other])
    commands._ensure_pid_file(tmp_path)
    assert not (tmp_path / "daemon.pid").exists()
    same = FakeProc(212, {"HOME": str(Path.home())})
    monkeypatch.setattr(commands, "iter_daemon_processes", lambda **k: [other, same])
    commands._ensure_pid_file(tmp_path)
    assert (tmp_path / "daemon.pid").read_text(encoding="utf-8") == "212"


async def test_run_daemon_kills_only_same_home_duplicates(tmp_path, monkeypatch):
    # Intentional change: _run_daemon no longer kills duplicates at all.
    # dispatch("run") takes the instance lock first and exits 1 if another
    # daemon holds it, so a working daemon's queue is never destroyed here.
    other = FakeProc(311, {"HOME": "/other/home"})
    same = FakeProc(312, {"HOME": str(Path.home())})
    monkeypatch.setattr(commands, "iter_daemon_processes", lambda **k: [other, same])
    monkeypatch.setattr(commands, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(commands, "_READY_FILE", tmp_path / "ready")
    monkeypatch.setattr(commands, "_write_pid", lambda: None)
    monkeypatch.setattr(commands, "_remove_pid", lambda *a, **k: None)

    async def bootstrap(*a, **k):
        return None

    monkeypatch.setattr("mnemostroma.core.bootstrap.bootstrap", bootstrap)
    await commands._run_daemon()
    assert other.killed is False
    assert same.killed is False


# ── cli dispatch("run") hard exit ─────────────────────────────────────────

class FakeStream:
    def __init__(self):
        self.buffer = ""
        self.flushed = False

    def write(self, text):
        self.buffer += text

    def flush(self):
        self.flushed = True


def _patched_run(monkeypatch, exit_calls, flushed_at_exit, stream, run_impl):
    monkeypatch.setattr(commands, "_ensure_manifest", lambda: Path("manifest.json"))
    monkeypatch.setattr(commands, "_check_environment_ready", lambda *a: None)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", FakeStream())

    def fake_run(coro):
        coro.close()
        return run_impl()

    monkeypatch.setattr(asyncio, "run", fake_run)

    def fake_exit(code):
        exit_calls.append(code)
        flushed_at_exit.append(stream.flushed)

    monkeypatch.setattr(os, "_exit", fake_exit)


def test_dispatch_run_exits_after_asyncio_run_with_flush(monkeypatch):
    monkeypatch.chdir(".")  # `run` changes the folder; this restores it
    stream, exit_calls, flushed_at_exit, order = FakeStream(), [], [], []

    def run_impl():
        order.append("run")
        stream.write("daemon-output\n")

    _patched_run(monkeypatch, exit_calls, flushed_at_exit, stream, run_impl)
    commands.dispatch(SimpleNamespace(command="run", args=[]))
    assert order == ["run"]
    assert exit_calls == [0]
    assert flushed_at_exit == [True]
    assert stream.buffer == "daemon-output\n"


def test_dispatch_run_no_hard_exit_when_daemon_raises_system_exit(monkeypatch):
    monkeypatch.chdir(".")  # `run` changes the folder; this restores it
    stream, exit_calls, flushed_at_exit = FakeStream(), [], []

    def run_impl():
        raise SystemExit(3)

    _patched_run(monkeypatch, exit_calls, flushed_at_exit, stream, run_impl)
    with pytest.raises(SystemExit):
        commands.dispatch(SimpleNamespace(command="run", args=[]))
    assert exit_calls == []


def test_exit_without_teardown_flushes_output_in_subprocess():
    code = (
        "import sys; sys.stdout.write('hard-exit-marker\\n');"
        "from mnemostroma.cli.commands import _exit_without_teardown;"
        "_exit_without_teardown()"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, timeout=20, env=env)
    assert proc.returncode == 0
    assert "hard-exit-marker" in proc.stdout
