"""The direct line: Claude Code stays connected while the proxy is down."""
import asyncio
import gc
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemostroma.cli import commands
from mnemostroma.integration import direct_line, http_proxy
from mnemostroma.integration.direct_line import HOST, Keeper, Line, listening_socket, proxy_lock


def free_port():
    with listening_socket(0) as sock:
        return sock.getsockname()[1]


# ── Who has the port ──────────────────────────────────────────────────

class World:
    """A keeper with everything around it replaced, and a clock."""

    def __init__(self):
        self.needed, self.works, self.answers, self.told, self.open, self.now = True, True, False, [], False, 0.0
        self.refused = False

        async def answers():
            return self.answers

        self.keeper = Keeper(self, lambda: self.needed, lambda: self.works, answers, self.told.append)

    async def take(self):
        self.open = not self.refused
        return self.open

    def give_back(self):
        self.open = False

    async def go(self, seconds):
        for _ in range(int(seconds * 4)):
            self.now += 0.25
            await self.keeper.look(self.now)


@pytest.fixture
def world():
    return World()


async def test_a_restart_is_waited_for(world):
    await world.go(5)
    world.works = False
    await world.go(5)
    world.works = True
    await world.go(1)
    world.works = False
    await world.go(5)  # counted from the last time it worked
    assert not world.open and not world.told


async def test_the_port_is_taken_and_given_back(world):
    world.works = False
    await world.go(7)
    assert world.open and len(world.told) == 1 and "NOT recorded" in world.told[0]
    world.works = True
    await world.go(0.25)
    assert not world.open and len(world.told) == 1
    await world.go(31)
    assert len(world.told) == 2 and "recorded" in world.told[1]
    world.works = False
    await world.go(5)
    assert not world.open  # a new outage, a new wait


async def test_a_proxy_that_fails_again_and_again(world):
    world.works = False
    await world.go(7)
    for _ in range(5):
        world.works = True
        await world.go(1)
        world.works = False
        await world.go(0.25)
        assert world.open
    assert len(world.told) == 1


@pytest.mark.parametrize("state", [{"needed": False}, {"answers": True}])
async def test_the_port_is_left_alone(world, state):
    """Claude Code does not use it, or somebody else (a proxy of an older release) serves it."""
    world.works = False
    for name, value in state.items():
        setattr(world, name, value)
    await world.go(20)
    assert not world.open and not world.told


async def test_open_conversations_keep_the_line_after_claude_off(world):
    await world.go(1)
    world.needed = False
    world.works = False  # the proxy goes only after `claude off`
    await world.go(20)
    assert world.open


async def test_nothing_is_announced_before_it_is_true(world):
    world.works, world.refused = False, True
    await world.go(20)
    assert not world.told
    world.refused = False
    await world.go(0.25)
    assert world.open and world.told


# ── What passes ───────────────────────────────────────────────────────

@pytest.fixture
async def there(monkeypatch):
    """A server that answers ``a`` with two pieces, the second one on demand."""
    state = SimpleNamespace(got=[], more=asyncio.Event())

    async def serve(reader, writer):
        while data := await reader.read(1000):
            state.got.append(data)
            writer.write(b"one ")
            await writer.drain()
            await state.more.wait()
            writer.write(b"two")
        writer.write(b" bye")
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    state.port = server.sockets[0].getsockname()[1]
    real = asyncio.open_connection

    async def connect(host, port, **kw):
        if host in (HOST, "other.example"):
            state.asked = host, port
            host, port = "127.0.0.1", state.port
        return await real(host, port, **kw)

    monkeypatch.setattr(direct_line.asyncio, "open_connection", connect)
    yield state
    state.more.set()
    server.close()


@pytest.fixture
async def line():
    line = Line(free_port())
    assert await line.take()
    yield line
    line.give_back()


async def connect(line, address, rest=b""):
    reader, writer = await asyncio.open_connection("127.0.0.1", line._port)
    writer.write(f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n\r\n".encode() + rest)
    assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
    return reader, writer


async def test_bytes_pass_unchanged_both_ways(line, there):
    reader, writer = await connect(line, f"{HOST}:443", b"\x16\x03sent at once")
    assert await reader.read(1000) == b"one "
    there.more.set()
    writer.write_eof()  # the last words of the other side still arrive
    assert await reader.read(-1) == b"two bye"
    assert there.got == [b"\x16\x03sent at once"] and there.asked == (HOST, 443)


async def test_an_answer_is_finished_and_the_next_request_goes_to_the_proxy(line, there):
    reader, writer = await connect(line, f"{HOST}:443", b"first")
    assert await reader.read(1000) == b"one "
    line.give_back()
    there.more.set()
    assert await reader.read(1000) == b"two"
    writer.write(b"second")
    assert await asyncio.wait_for(reader.read(1000), 2) == b""
    assert there.got == [b"first"]
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", line._port)


async def test_other_connections_outlast_the_line(line, there):
    reader, writer = await connect(line, "other.example:443", b"first")
    there.more.set()
    await asyncio.sleep(0.05)
    line.give_back()
    writer.write(b"second")
    await asyncio.sleep(0.05)
    assert there.got == [b"first", b"second"]
    writer.close()


async def test_a_long_request_is_finished_after_the_line_is_gone(line, there):
    silent = []

    async def listen(reader, writer):
        while data := await reader.read(1000):
            silent.append(data)

    server = await asyncio.start_server(listen, "127.0.0.1", 0)
    there.port = server.sockets[0].getsockname()[1]
    _, writer = await connect(line, f"{HOST}:443", b"first half, ")
    await asyncio.sleep(0.05)
    line.give_back()
    writer.write(b"second half")
    await asyncio.sleep(0.05)
    assert b"".join(silent) == b"first half, second half"
    writer.close()
    server.close()


async def test_the_other_side_closes_first(line, there):
    async def one_word(reader, writer):
        writer.write(b"done")
        writer.close()

    server = await asyncio.start_server(one_word, "127.0.0.1", 0)
    there.port = server.sockets[0].getsockname()[1]
    reader, writer = await connect(line, "other.example:443")
    assert await asyncio.wait_for(reader.read(-1), 2) == b"done"
    writer.close()
    server.close()


async def test_an_answer_outlives_the_garbage_collector(line, there):
    reader, writer = await connect(line, f"{HOST}:443", b"first")
    assert await reader.read(1000) == b"one "
    writer.write_eof()
    await asyncio.sleep(0.05)
    await asyncio.to_thread(gc.collect)
    there.more.set()
    assert await asyncio.wait_for(reader.read(-1), 2) == b"two bye"


async def test_a_closed_side_waits_for_words_but_not_for_silence(line, there, monkeypatch):
    monkeypatch.setattr(direct_line, "_QUIET_SEC", 0.4)
    over = asyncio.Event()

    async def slow(reader, writer):
        await reader.read(-1)
        for _ in range(4):
            await asyncio.sleep(0.2)
            writer.write(b"word ")
        await over.wait()
        writer.close()

    server = await asyncio.start_server(slow, "127.0.0.1", 0)
    there.port = server.sockets[0].getsockname()[1]
    reader, writer = await connect(line, f"{HOST}:443", b"first")
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(-1), 3) == b"word " * 4
    await asyncio.sleep(0.05)
    assert not line._joined
    over.set()
    server.close()


async def test_what_is_not_a_tunnel_is_refused(line):
    from mnemostroma import watchdog
    assert await asyncio.to_thread(direct_line.is_direct, line._port)
    assert not await watchdog._proxy_healthy(2, line._port)  # `claude on` relies on it
    assert not await asyncio.to_thread(direct_line.is_direct, free_port())


@pytest.mark.parametrize("address", ["127.0.0.1:1", "nonsense", "127.0.0.1:x"])
async def test_an_unreachable_address(line, address):
    reader, writer = await asyncio.open_connection("127.0.0.1", line._port)
    writer.write(f"CONNECT {address} HTTP/1.1\r\n\r\n".encode())
    assert (await asyncio.wait_for(reader.read(-1), 5)).startswith(b"HTTP/1.1 502 ")


# ── The proxy takes the port ──────────────────────────────────────────

async def test_the_proxy_gets_the_port_from_the_line(line, monkeypatch, tmp_path):
    monkeypatch.setattr(http_proxy, "_MNEMO_DIR", tmp_path)
    works = proxy_lock(tmp_path, line._port)
    assert works.holder() is None
    lock, sock = await http_proxy._take_port(line._port)
    assert works.holder()
    lock.release()
    sock.close()
    assert works.holder() is None


async def test_a_look_at_the_lock_does_not_stop_the_proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(http_proxy, "_MNEMO_DIR", tmp_path)
    port = free_port()
    passing = proxy_lock(tmp_path, port)
    assert passing.acquire()
    asyncio.get_running_loop().call_later(0.3, passing.release)
    lock, sock = await http_proxy._take_port(port)
    lock.release()
    sock.close()


async def test_an_earlier_proxy_is_stopped_and_a_stranger_is_not(monkeypatch, tmp_path):
    monkeypatch.setattr(http_proxy, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(http_proxy, "_PORT_WAIT_SEC", 1)
    port = free_port()
    hold = ("import sys,time\nfrom pathlib import Path\nfrom mnemostroma.integration.direct_line import proxy_lock\n"
            f"l=proxy_lock(Path({str(tmp_path)!r}),{port}); l.acquire(); print('held',flush=True); time.sleep(30)")
    held = subprocess.Popen([sys.executable, "-c", hold], stdout=subprocess.PIPE)
    try:
        held.stdout.readline()
        with pytest.raises(SystemExit):
            await http_proxy._take_port(port)
        assert held.poll() is None  # not the proxy: left alone
        monkeypatch.setattr("mnemostroma.core.proc_match.runs_module", lambda cmd, module: True)
        lock, sock = await http_proxy._take_port(port)
        lock.release()
        sock.close()
        assert held.wait(5) != 0
    finally:
        held.kill()


# ── Around it ─────────────────────────────────────────────────────────

def test_it_loads_nothing_that_an_update_can_break():
    code = ("import sys\nimport mnemostroma.integration.direct_line\n"
            "print([m for m in sys.modules if m.startswith('mnemostroma')])\n"
            "print([m for m, v in sys.modules.items() if 'site-packages' in str(getattr(v, '__file__', ''))"
            " and not m.startswith(('mnemostroma', '_')) and m not in sys.argv])")
    ours, others = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                  check=True).stdout.splitlines()
    assert "mnemostroma.core" not in ours and len(eval(ours)) == 5
    assert eval(others) == []


def test_status_says_that_nothing_is_recorded(monkeypatch, tmp_path, capsys):
    from mnemostroma.setup import claude_settings
    monkeypatch.setattr(claude_settings, "is_on", lambda path: True)
    monkeypatch.setattr("mnemostroma.integration.direct_line.is_direct", lambda: True)

    async def down(timeout):
        return False

    monkeypatch.setattr("mnemostroma.watchdog._proxy_healthy", down)
    with pytest.raises(SystemExit):
        commands._cmd_claude("status")
    assert "not recorded" in capsys.readouterr().out


def test_both_copies_of_the_unit_are_the_same_and_installed():
    root = Path(__file__).parent.parent
    texts = {(root / d / "mnemostroma-direct.service").read_text()
             for d in ("scripts/linux", "src/mnemostroma/service_templates/linux")}
    assert len(texts) == 1 and "mnemostroma.integration.direct_line" in texts.pop()
