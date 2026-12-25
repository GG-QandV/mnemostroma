# SPDX-License-Identifier: FSL-1.1-MIT
"""The daemon must stop while clients keep their IPC connections open (audit D-05)."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from mnemostroma import ipc_server


@pytest.fixture
async def ipc(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc_server, "SOCKET_PATH", tmp_path / "d.sock")
    monkeypatch.setattr(ipc_server, "_READY_FILE", tmp_path / "ready")
    monkeypatch.setattr(ipc_server, "_CLOSE_TIMEOUT", 0.5)
    state = SimpleNamespace(delay=0, started=asyncio.Event(), done=[])

    async def dispatch(tool, args):
        state.started.set()
        await asyncio.sleep(state.delay)
        state.done.append(tool)
        return {"ok": True}

    state.server = ipc_server.IPCServer(SimpleNamespace(dispatch=dispatch))
    state.task = asyncio.create_task(state.server.serve())
    while not (tmp_path / "ready").exists():
        await asyncio.sleep(0.01)
    state.connect = lambda: asyncio.open_unix_connection(str(tmp_path / "d.sock"))
    yield state
    state.task.cancel()


async def stop(state, timeout=3):
    state.task.cancel()
    done, _ = await asyncio.wait([state.task], timeout=timeout)
    assert done, "IPC server did not stop"
    assert state.task.cancelled()


def request(tool="t"):
    return json.dumps({"id": 1, "tool": tool}).encode() + b"\n"


async def test_stops_with_idle_persistent_connections(ipc, monkeypatch):
    monkeypatch.setattr(ipc_server, "_CLOSE_TIMEOUT", 30)  # idle clients must not use it up
    clients = [await ipc.connect() for _ in range(4)]  # what the proxy pool holds
    for reader, writer in clients:
        writer.write(request())
        assert json.loads(await reader.readline())["result"] == {"ok": True}
    await stop(ipc)
    for reader, _ in clients:
        assert await asyncio.wait_for(reader.read(), 1) == b""
    assert ipc.server._clients == {}
    with pytest.raises(OSError):
        await ipc.connect()


async def test_running_request_finishes_before_stop(ipc):
    ipc.delay = 0.2
    _, writer = await ipc.connect()
    writer.write(request("observe"))
    await asyncio.wait_for(ipc.started.wait(), 1)
    await stop(ipc)
    assert ipc.done == ["observe"]


async def test_stuck_request_does_not_block_stop(ipc):
    ipc.delay = 60
    _, writer = await ipc.connect()
    writer.write(request())
    await asyncio.wait_for(ipc.started.wait(), 1)
    await stop(ipc)
    assert ipc.done == []
    await asyncio.sleep(0.05)
    assert ipc.server._clients == {}  # cancelled, not left running


async def test_closed_client_is_forgotten(ipc):
    _, writer = await ipc.connect()
    writer.write(request())
    await asyncio.wait_for(ipc.started.wait(), 1)
    writer.close()
    for _ in range(50):
        if not ipc.server._clients:
            break
        await asyncio.sleep(0.02)
    assert ipc.server._clients == {}
