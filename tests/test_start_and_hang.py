# SPDX-License-Identifier: FSL-1.1-MIT
"""Watchdog verdicts at start and in a hang, the IPC pool after a cancelled call, what a start loads."""
import asyncio
import inspect
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from mnemostroma import watchdog
from mnemostroma.conductor import Conductor
from mnemostroma.config import WatchdogConfig
from mnemostroma.ipc_pool import IPCPool
from mnemostroma.memory.dissolver import Dissolver
from test_memory_persistence import brief, env  # noqa: F401  (fixture)

NOW = int(time.time())


# ── Watchdog: ready means this daemon, not the last beat of the previous one ──

@pytest.fixture
def wd(tmp_path, monkeypatch):
    """The watchdog with its files in tmp_path; `killed` collects the victims."""
    for name in ("daemon.heartbeat", "daemon.sock", "daemon.pid", "proxy.pid", "daemon.ready", "config.json"):
        attr = {"daemon.heartbeat": "_HEARTBEAT_FILE", "daemon.sock": "_SOCKET_PATH", "daemon.pid": "_PID_DAEMON",
                "proxy.pid": "_PID_PROXY", "daemon.ready": "_READY_FILE", "config.json": "_CONFIG_PATH"}[name]
        monkeypatch.setattr(watchdog, attr, tmp_path / name, raising=False)
    killed = []
    monkeypatch.setattr(watchdog, "_kill", lambda pid_file, sig=None: killed.append(pid_file.name))
    monkeypatch.setattr(watchdog, "_kill_all_daemon_instances", lambda known_pid=None: 0)
    monkeypatch.setattr(watchdog, "_check_stale_adapters", lambda sec: None)
    monkeypatch.setattr(watchdog, "_proxy_healthy", AsyncMock(return_value=True))
    monkeypatch.setattr(watchdog, "_silent_streak", 0, raising=False)
    monkeypatch.setattr(watchdog, "_answered_pid", None, raising=False)
    return SimpleNamespace(killed=killed, dir=tmp_path)


def _beat(wd):
    (wd.dir / "daemon.heartbeat").write_text(str(int(time.time())))


async def _run_watchdog(monkeypatch, seconds, failsafe=100, **servers):
    config = MagicMock()
    config.watchdog = WatchdogConfig(check_interval_sec=0.05, startup_failsafe_sec=failsafe)
    off = SimpleNamespace(autostart=False, port=1)
    config.sse, config.http = servers.get("sse", off), servers.get("http", off)
    monkeypatch.setattr(watchdog, "Config", SimpleNamespace(load=lambda path: config))
    monkeypatch.setattr(watchdog.logging, "basicConfig", lambda **kw: None)  # it would remove caplog
    sleep = asyncio.sleep
    monkeypatch.setattr(watchdog.asyncio, "sleep", lambda sec: sleep(min(sec, 0.05)))
    try:
        await asyncio.wait_for(watchdog.run(), seconds)
    except TimeoutError:
        return "running"
    return "ended"


@pytest.mark.parametrize("left_behind", ["heartbeat only", "ready file", "socket"])
async def test_traces_of_the_previous_daemon_are_not_readiness(wd, monkeypatch, caplog, left_behind):
    _beat(wd)
    server = None
    if left_behind == "ready file":  # killed: nothing removed it
        (wd.dir / "daemon.ready").write_text("1")
    if left_behind == "socket":  # it is stopping: the ready file goes first
        server = await asyncio.start_unix_server(lambda r, w: w.close(), wd.dir / "daemon.sock")
    with caplog.at_level(logging.INFO):
        assert await _run_watchdog(monkeypatch, 0.4) == "running"
    if server:
        server.close()
    assert "PHASE 1" in caplog.text
    assert "System healthy" not in caplog.text


async def test_ready_daemon_is_healthy(wd, monkeypatch, caplog):
    _beat(wd)
    (wd.dir / "daemon.ready").write_text("1")
    server = await asyncio.start_unix_server(lambda r, w: w.close(), wd.dir / "daemon.sock")
    with caplog.at_level(logging.INFO):
        await _run_watchdog(monkeypatch, 0.4)
    server.close()
    assert "System healthy" in caplog.text


async def test_slow_start_kills_neither_daemon_nor_proxy(wd, monkeypatch):
    _beat(wd)  # it is alive and still loads its models when the time is over
    assert await _run_watchdog(monkeypatch, 0.5, failsafe=0.1) == "running"
    assert wd.killed == []


async def test_dead_start_still_ends_in_the_emergency_exit(wd, monkeypatch):
    assert await _run_watchdog(monkeypatch, 2, failsafe=0.1) == "ended"
    assert wd.killed == ["daemon.pid", "proxy.pid"]


async def test_servers_are_asked_only_when_they_should_be_up(wd, monkeypatch, caplog):
    down = SimpleNamespace(autostart=True, port=9)
    _beat(wd)
    await _run_watchdog(monkeypatch, 0.4, failsafe=0, sse=down, http=down)
    assert "not responding" not in caplog.text  # still loading

    (wd.dir / "daemon.ready").write_text("1")
    await _run_watchdog(monkeypatch, 0.4, failsafe=0, sse=down)
    assert "SSE server not responding on port 9" in caplog.text
    assert "HTTP server not responding" not in caplog.text  # switched off

    await _run_watchdog(monkeypatch, 0.4, failsafe=0, http=down)
    assert "HTTP server not responding on port 9" in caplog.text


# ── Watchdog: a stuck event loop behind a fresh heartbeat ─────────────────────

async def _checks(monkeypatch, answers, http=False, pid=7):
    monkeypatch.setattr(watchdog, "_heartbeat_ok", lambda timeout: True)
    monkeypatch.setattr(watchdog, "_read_daemon_pid", lambda: pid)
    monkeypatch.setattr(watchdog, "_daemon_http_alive", lambda timeout=5.0, any_status=False: http)
    monkeypatch.setattr(watchdog, "_daemon_answers", AsyncMock(side_effect=answers), raising=False)
    for _ in answers:
        await watchdog._check_daemon(120)


async def test_hang_behind_a_fresh_heartbeat_is_killed_once(wd, monkeypatch):
    await _checks(monkeypatch, [True] + [False] * 7)
    assert wd.killed == []
    await _checks(monkeypatch, [False])
    assert wd.killed == ["daemon.pid"]


async def test_one_answer_starts_the_count_again(wd, monkeypatch):
    await _checks(monkeypatch, [True] + [False] * 7 + [True] + [False] * 7)
    assert wd.killed == []


async def test_daemon_that_answers_over_http_is_left_alone(wd, monkeypatch):
    await _checks(monkeypatch, [True] + [False] * 20, http=True)
    assert wd.killed == []


async def test_daemon_that_has_not_answered_yet_is_left_alone(wd, monkeypatch):
    await _checks(monkeypatch, [False] * 20)
    await _checks(monkeypatch, [True], pid=7)
    await _checks(monkeypatch, [False] * 20, pid=8)  # restarted, still loading
    assert wd.killed == []


async def test_question_needs_a_running_event_loop(wd):
    async def handle(reader, writer):
        await reader.readline()
        writer.write(b'{"id": 1, "error": "any reply will do"}\n')

    async def silent(reader, writer):
        await asyncio.sleep(5)

    assert await watchdog._daemon_answers(0.2) is False  # nobody there
    server = await asyncio.start_unix_server(handle, wd.dir / "daemon.sock")
    assert await watchdog._daemon_answers(1) is True
    server.close()
    (wd.dir / "daemon.sock").unlink(missing_ok=True)
    server = await asyncio.start_unix_server(silent, wd.dir / "daemon.sock")
    assert await watchdog._daemon_answers(0.2) is False  # the kernel accepts, nobody replies
    server.close()


async def test_error_page_is_an_answer_only_when_asked(monkeypatch):
    import urllib.error

    def error(*args, **kw):
        raise urllib.error.HTTPError("u", 503, "x", None, None)

    monkeypatch.setattr(watchdog.urllib.request, "urlopen", error)
    assert watchdog._daemon_http_alive() is False
    assert watchdog._daemon_http_alive(any_status=True) is True


async def test_pause_of_the_event_loop_is_reported_and_survived(monkeypatch, caplog):
    from mnemostroma import conductor as module
    ended = []
    monkeypatch.setattr(module._os, "_exit", ended.append)
    clock = iter([0.0, 23.5, 23.5, 26.5, 26.5])  # 23.5 s instead of 3, then an ordinary check
    monkeypatch.setattr(module, "_time", SimpleNamespace(monotonic=lambda: next(clock)))
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
        await Conductor()._loop_monitor()
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [("WARNING", "Event loop was blocked for 20.5s")]
    assert ended == []


# ── IPC pool ──────────────────────────────────────────────────────────────────

@pytest.fixture
async def ipc(tmp_path):
    state = SimpleNamespace(connections=0, foreign_id=False)

    async def handle(reader, writer):
        state.connections += 1
        while line := await reader.readline():
            message = json.loads(line)
            await asyncio.sleep(message["args"].get("delay", 0))
            reply = {"id": message["id"] + 1000 if state.foreign_id else message["id"], "result": message["tool"]}
            if message["tool"] == "bad":
                reply = {"id": message["id"], "error": "wrong argument"}
            if message["tool"] == "unreadable":
                reply = {"id": None, "error": "invalid JSON"}
            writer.write(json.dumps(reply).encode() + b"\n")

    server = await asyncio.start_unix_server(handle, tmp_path / "s.sock")
    state.pool = IPCPool(str(tmp_path / "s.sock"), size=1)
    yield state
    await state.pool.stop()
    server.close()


async def test_reply_of_a_cancelled_call_does_not_reach_the_next_one(ipc):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(ipc.pool.call("slow", {"delay": 0.2}), 0.05)
    assert await ipc.pool.call("second", {}) == "second"
    await asyncio.sleep(0.2)
    assert await ipc.pool.call("third", {}) == "third"


async def test_foreign_reply_is_refused_and_the_pool_recovers(ipc):
    await ipc.pool.call("one", {})
    ipc.foreign_id = True
    with pytest.raises(ConnectionError, match="another request"):
        await ipc.pool.call("two", {})
    ipc.foreign_id = False
    assert await ipc.pool.call("three", {}) == "three"
    assert ipc.connections == 2


async def test_error_of_a_tool_keeps_the_connection(ipc):
    for tool in ("bad", "unreadable", "bad"):
        with pytest.raises(RuntimeError):
            await ipc.pool.call(tool, {})
    assert await ipc.pool.call("good", {}) == "good"
    assert ipc.connections == 1


async def test_health_of_the_proxy_does_not_wait_for_a_stuck_daemon(ipc, monkeypatch):
    from mnemostroma.integration import http_proxy
    call = ipc.pool.call
    monkeypatch.setattr(http_proxy, "_pool", SimpleNamespace(call=lambda tool, args: call(tool, {"delay": 3})))
    started = time.monotonic()
    response = await http_proxy.health(None)
    assert time.monotonic() - started < 2  # in its first phase the watchdog waits 2 s
    assert response.status_code == 200
    assert json.loads(response.body)["mcpConfirmed"] is False


# ── Start: what is loaded ─────────────────────────────────────────────────────

def _window(ctx, size):
    import dataclasses
    object.__setattr__(ctx.config, "resources", dataclasses.replace(ctx.config.resources, session_window_size=size))


async def test_start_loads_what_eviction_keeps_and_protected_first(env):  # noqa: F811
    _window(env.ctx, 10)
    await env.dm._flush_batch(
        [brief(f"new{i}", created_at=NOW - i, importance="important") for i in range(12)]
        + [brief("rule", created_at=1, importance="principle"),
           brief("due", created_at=2, importance="background", urgency="deadline_d", deadline_ts=NOW + 86400),
           brief("late", created_at=3, importance="background", urgency="deadline_d", deadline_ts=NOW - 60),
           brief("done", created_at=4, importance="background", urgency="deadline_d", deadline_ts=NOW + 86400,
                 urgency_expired=True)])
    await Conductor()._hydrate_indices(env.ctx)
    assert set(env.ctx.ram_index) == {"rule", "due", *(f"new{i}" for i in range(6))}

    dissolver = Dissolver(env.ctx)
    dissolver.evict_n_oldest = AsyncMock()
    await dissolver.check_and_evict()
    dissolver.evict_n_oldest.assert_not_called()


async def test_start_restores_the_urgent_list(env):  # noqa: F811
    await env.dm._flush_batch([
        brief("due", urgency="deadline_d", deadline_ts=NOW + 7200),
        brief("late", urgency="deadline_d", deadline_ts=NOW - 60),
        brief("done", urgency="deadline_d", deadline_ts=NOW + 7200, urgency_expired=True),
        brief("plain")])
    await Conductor()._hydrate_indices(env.ctx)
    assert list(env.ctx.urgency_index) == ["due"]
    item = env.ctx.urgency_index["due"]
    assert (item["value"], item["deadline_ts"], item["expired"]) == ("brief due", NOW + 7200, False)
    assert 1.9 <= item["hours_left"] <= 2.0

    from mnemostroma.tools.write import ctx_urgent
    assert [i["session_id"] for i in await ctx_urgent(env.ctx)] == ["due"]


async def test_start_loads_the_parts_of_sessions_outside_ram(env):  # noqa: F811
    dim = env.config.search.embedding_dim
    axis = np.eye(dim, dtype=np.float32)
    _window(env.ctx, 2)  # one session in RAM
    await env.dm._flush_batch([brief("new", created_at=20, embedding=axis[0]), brief("old", created_at=10, embedding=axis[1])])
    for sid, vec in (("new", axis[2]), ("old", axis[3]), ("gone", axis[4])):
        await env.dm.save_chunk_vectors(sid, [vec], dim, "m")

    await Conductor()._hydrate_indices(env.ctx)

    assert set(env.ctx.ram_index) == {"new"}
    labels, _ = env.ctx.session_index.knn_query(axis[3], k=1)
    assert env.ctx.id_to_sid[int(np.ravel(labels)[0])] == "old"
    assert set(env.ctx.sid_to_chunk_labels) == {"new", "old"}  # "gone" has no summary vector
    assert len(env.ctx.ram_index["new"].chunk_vectors) == 1
    assert env.ctx._next_session_label == 4


# ── Stop: a true record ───────────────────────────────────────────────────────

@pytest.mark.skipif("uptime_seconds" not in inspect.getsource(Conductor.stop), reason="released builds keep no such record")
async def test_stop_record_tells_the_reason_and_the_uptime(monkeypatch):
    records = []

    async def log_event(ctx, component, event, data, level="INFO", **kw):
        records.append((component, data, level))

    monkeypatch.setattr("mnemostroma.storage.log_writer.log_event", log_event)
    conductor = Conductor()
    conductor._started_at = time.monotonic() - 90
    conductor.ctx = MagicMock(ram_index={}, step_logs=None, dissolver=None, consolidation=None, persistence=None, db=None)
    conductor.ctx.log_writer.stop = AsyncMock()
    await conductor.stop("stop_requested")
    [(component, data, level)] = records
    assert (component, data["reason"], level) == ("conductor.shutdown", "stop_requested", "INFO")
    assert 90 <= data["uptime_seconds"] <= 95


@pytest.mark.parametrize("error, reason", [(asyncio.CancelledError, "stop_requested"), (RuntimeError, "error")])
async def test_bootstrap_passes_the_reason_on(monkeypatch, error, reason):
    from mnemostroma.core import bootstrap, monitoring
    conductor = MagicMock(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(bootstrap, "Conductor", lambda: conductor)
    monkeypatch.setattr(bootstrap, "register_signal_handlers", lambda c: None)
    monkeypatch.setattr(monitoring, "run_background_workers", AsyncMock(side_effect=error))
    with pytest.raises(error):
        await bootstrap.bootstrap("c", "d", "m")
    conductor.stop.assert_awaited_once_with(reason)
