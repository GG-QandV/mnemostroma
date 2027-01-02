# SPDX-License-Identifier: FSL-1.1-MIT
"""Port 8767 between a client that trusts our certificate and a stand-in for Anthropic."""
import asyncio
import gc
import gzip
import json
import ssl
import stat

import pytest

from mnemostroma.integration import direct_line
from mnemostroma.integration.claude_capture import Capture
from mnemostroma.integration.claude_tunnel import HOST, Delivery, Door
from mnemostroma.integration.common import IPCToolError
from mnemostroma.integration.http1 import Follower
from mnemostroma.setup.claude_cert import claude_certificate

HEAD = (b"POST /v1/messages?beta=true HTTP/1.1\r\nHost: api.anthropic.com\r\nx-api-key: KEYKEY\r\n"
        b"User-Agent: claude-cli/2.1.358 (external, claude-desktop)\r\nX-Claude-Code-Session-Id: s1\r\n"
        b"Accept-Encoding: gzip, deflate, br, zstd\r\n")


def talk(*lines, tools=("Read",)):
    messages = [{"role": "assistant" if n % 2 else "user", "content": line} for n, line in enumerate(lines)]
    return json.dumps({"messages": messages, "tools": [{"name": t} for t in tools], "stream": True}).encode()


def asked(body):
    return HEAD + b"Content-Length: %d\r\n\r\n" % len(body) + body


def spoken(text, stop="end_turn"):
    events = [{"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
              {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
              {"type": "message_delta", "delta": {"stop_reason": stop}}]
    return "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode()


def chunked(body, size=11):
    pieces = [body[i:i + size] for i in range(0, len(body), size)]
    return b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in pieces) + b"0\r\n\r\n"


STREAM = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nRequest-Id: r1\r\n"


class World:
    """The door, the stand-in behind it and what was recorded."""

    async def start(self, folder):
        self.authority, server = claude_certificate(folder)
        self.shown = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.shown.load_cert_chain(server)
        self.got, self.replies, self.records, self.connections = bytearray(), [], {}, 0
        self.trusted = ssl.create_default_context(cafile=str(self.authority))
        self.upstream = await asyncio.start_server(self._answer, "127.0.0.1", 0, ssl=self.shown)
        self.plain = await asyncio.start_server(self._echo, "127.0.0.1", 0)
        self.open()

    def open(self, trusted=None, capture=True):
        taken = Capture(lambda r: self.records.__setitem__(r["session_id"], r)) if capture else None
        port = self.upstream.sockets[0].getsockname()[1]
        self.door = Door(taken, self.shown, self.plain.sockets[0].getsockname(),
                         ("127.0.0.1", port, trusted or self.trusted))

    async def _answer(self, reader, writer):
        self.connections += 1
        while self.replies:
            data = await reader.read(65536)
            if not data:
                break
            self.got += data
            if self.ready(bytes(self.got)):
                for piece in self.replies.pop(0):
                    writer.write(piece)
                    await writer.drain()
                    await asyncio.sleep(0)
        writer.close()

    def ready(self, got):
        return got.endswith(self.last)

    async def _echo(self, reader, writer):
        while data := await reader.read(65536):
            writer.write(b"plain:" + data)
        writer.close()

    async def connect(self, address=f"{HOST}:443"):
        outer = await asyncio.start_server(self.door.serve, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(*outer.sockets[0].getsockname())
        writer.write(f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n\r\n".encode())
        return reader, writer, (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0]

    async def claude(self, request, size=65536):
        reader, writer, line = await self.connect()
        assert b" 200 " in line
        await writer.start_tls(self.trusted, server_hostname=HOST)
        for start in range(0, len(request), size):
            writer.write(request[start:start + size])
            await writer.drain()
        return reader, writer

    async def exchange(self, request, *reply, size=65536, last=None):
        self.last, self.replies = last or request[-20:], [reply]
        reader, writer = await self.claude(request, size)
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        await self.settle()
        return answer

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0.005)

    @property
    def texts(self):
        return [r["text"] for r in self.records.values()]


@pytest.fixture
async def world(tmp_path):
    world = World()
    await world.start(tmp_path)
    yield world
    world.upstream.close()
    world.plain.close()


@pytest.mark.parametrize("size", [1, 7, 1000, 65536])
@pytest.mark.parametrize("packed", [False, True])
async def test_the_bytes_are_the_same_and_the_exchange_is_recorded(world, size, packed):
    request, body = asked(talk("вопрос")), spoken("ответ")
    head = STREAM + (b"Content-Encoding: gzip\r\n" if packed else b"") + b"Transfer-Encoding: chunked\r\n\r\n"
    reply = head + chunked(gzip.compress(body) if packed else body)
    pieces = [reply[i:i + size] for i in range(0, len(reply), size)]

    assert await world.exchange(request, *pieces, size=size) == reply
    assert bytes(world.got) == request.replace(b"gzip, deflate, br, zstd", b"gzip")
    assert world.texts == ["[user]\nвопрос\n[assistant]\nответ"]
    assert world.door.unparsed == 0


async def test_several_requests_on_one_connection(world):
    first, count = asked(talk("one")), b"HEAD /v1/models HTTP/1.1\r\nHost: x\r\n\r\n"
    second = asked(talk("one", "1", "two"))
    world.last = b"Z" * 9
    world.ready = lambda got: got.endswith((first[-9:], count[-9:], second[-9:]))
    plain = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nContent-Type: application/json\r\n\r\n%s"
    message = json.dumps({"content": [{"type": "text", "text": "2"}], "stop_reason": "end_turn"}).encode()
    replies = [STREAM + b"Transfer-Encoding: chunked\r\n\r\n" + chunked(spoken("1")),
               b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n",  # to HEAD: no body follows
               b"HTTP/1.1 100 Continue\r\n\r\n" + plain % (len(message), message)]
    world.replies = [[r] for r in replies]
    reader, writer = await world.claude(first)
    assert await reader.readexactly(len(replies[0])) == replies[0]
    await world.settle()
    writer.write(count)
    assert await reader.readexactly(len(replies[1])) == replies[1]
    writer.write(second)
    assert await reader.readexactly(len(replies[2])) == replies[2]
    await world.settle()
    assert world.texts == ["[user]\none\n[assistant]\n1", "[user]\ntwo\n[assistant]\n2"]


async def test_an_error_of_the_server_is_not_repeated(world):
    reply = b"HTTP/1.1 529 Overloaded\r\nRetry-After: 7\r\nContent-Length: 2\r\n\r\n{}"
    assert await world.exchange(asked(talk("q")), reply) == reply
    assert world.got.count(b"POST") == 1 and world.connections == 1 and not world.records


async def test_an_answer_cut_off_is_kept(world):
    head = STREAM + b"Transfer-Encoding: chunked\r\n\r\n"
    await world.exchange(asked(talk("q")), head, chunked(spoken("half an answer"))[:-60])
    assert world.texts == ["[user]\nq\n[assistant]\nhalf an answer"]


async def test_a_line_stopped_before_the_answer_is_kept(world):
    world.last, world.replies = b"never", [[b""]]
    _, writer = await world.claude(asked(talk("q")))
    await world.settle()
    assert not world.records
    writer.close()
    await world.settle()
    assert world.texts == ["[user]\nq"]


async def test_a_cut_nonstreamed_answer_keeps_at_least_the_question(world):
    reply = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 99\r\n\r\n"
             b'{"content": [{"type": "text", "text": "hel')
    assert await world.exchange(asked(talk("q")), reply) == reply
    await world.settle()
    assert world.texts == ["[user]\nq"]


async def test_a_bad_line_in_the_middle_of_a_stream_keeps_what_was_said(world):
    events = [{"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
              {"type": "content_block_delta", "index": 0,
               "delta": {"type": "text_delta", "text": "half a thought"}}]
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
    body += b"data: {bad}\n\n"
    body += b'data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}\n\n'
    reply = STREAM + b"Transfer-Encoding: chunked\r\n\r\n" + chunked(body)
    assert await world.exchange(asked(talk("q")), reply) == reply
    await world.settle()
    assert world.texts == ["[user]\nq\n[assistant]\nhalf a thought"]


async def test_an_answer_without_a_length_ends_with_the_connection(world):
    await world.exchange(asked(talk("q")), STREAM + b"\r\n" + spoken("a"))
    assert world.texts == ["[user]\nq\n[assistant]\na"]


@pytest.mark.parametrize("request_, reply", [
    (HEAD + b"Content-Length: 5\r\n\r\n{bad}", STREAM + b"Content-Length: 2\r\n\r\nok"),
    (asked(b'{"messages": "odd", "tools": [1]}'), STREAM + b"Content-Length: 2\r\n\r\nok"),
    (asked(b"[]"), STREAM + b"Content-Length: 2\r\n\r\nok"),
    (asked(talk("q")), STREAM + b"Content-Length: 12\r\n\r\ndata: {bad}\n"),
    (asked(talk("q")), STREAM + b"Content-Encoding: zstd\r\nContent-Length: 2\r\n\r\nok"),
    (asked(talk("q")), STREAM + b"Transfer-Encoding: chunked\r\n\r\nXYZ\r\nrest"),
    (asked(talk("q")), b"no http at all\r\n\r\n"),
    (b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", b"\x00\x00"),
    (b"\x00\x01 no http at all\r\n\r\nand more", b"\xff\xfe\r\n\r\nanswer"),
])
async def test_what_cannot_be_read_still_passes(world, caplog, request_, reply):
    assert await world.exchange(request_, reply) == reply
    assert bytes(world.got) == request_.replace(b"gzip, deflate, br, zstd", b"gzip")
    assert world.texts in ([], ["[user]\nq"]) and world.door.unparsed == 1
    assert "KEYKEY" not in caplog.text


async def test_other_hosts_pass_closed(world):
    port = world.plain.sockets[0].getsockname()[1]
    reader, writer, line = await world.connect(f"127.0.0.1:{port}")
    assert b" 200 " in line
    writer.write(b"hello")
    assert await reader.readexactly(11) == b"plain:hello"
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), 2) == b"" and world.connections == 0


async def late(words, pause, over):
    """A server that speaks only after the other side has closed, then keeps silent."""
    async def serve(reader, writer):
        await reader.read(-1)
        for word in words:
            await asyncio.sleep(pause)
            writer.write(word)
        await over.wait()
        writer.close()
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_an_answer_outlives_the_garbage_collector(world):
    over = asyncio.Event()
    over.set()
    server, port = await late([b"answer"], 0.3, over)
    reader, writer, _ = await world.connect(f"127.0.0.1:{port}")
    writer.write_eof()
    await asyncio.sleep(0.05)
    await asyncio.to_thread(gc.collect)
    assert await asyncio.wait_for(reader.read(), 2) == b"answer"
    server.close()


async def test_a_closed_side_waits_for_words_but_not_for_silence(world, monkeypatch):
    monkeypatch.setattr(direct_line, "_QUIET_SEC", 0.4)
    over = asyncio.Event()
    server, port = await late([b"word "] * 4, 0.2, over)
    reader, writer, _ = await world.connect(f"127.0.0.1:{port}")
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), 3) == b"word " * 4
    writer.close()
    await asyncio.sleep(0.05)
    assert not world.door._joined
    over.set()
    server.close()


async def test_port_443_of_another_host_passes_closed(world, monkeypatch):
    opened = []
    real = asyncio.open_connection

    async def connect(*address, **options):
        opened.append((address, options))
        return await real(*(world.plain.sockets[0].getsockname() if address[0] == "x.example" else address))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    reader, writer, line = await world.connect("x.example:443")
    writer.write(b"\x16\x03")
    assert b" 200 " in line and await reader.readexactly(8) == b"plain:\x16\x03"
    assert (("x.example", 443), {}) in opened


async def test_without_capture_even_anthropic_passes_closed(world, monkeypatch):
    world.open(capture=False)
    opened = []

    async def connect(host, port, **options):
        opened.append((host, port, options))
        raise OSError
    real = asyncio.open_connection
    monkeypatch.setattr(asyncio, "open_connection",
                        lambda *a, **k: connect(*a, **k) if a[0] == HOST else real(*a, **k))
    assert b" 502 " in (await world.connect())[2]
    assert opened == [(HOST, 443, {})]


async def test_a_false_anthropic_is_refused(world):
    world.open(trusted=ssl.create_default_context())
    assert b" 502 " in (await world.connect())[2]
    assert not world.got


async def test_an_address_that_cannot_be_reached(world):
    for address in ("127.0.0.1:1", "nonsense", "127.0.0.1:x"):
        assert b" 502 " in (await world.connect(address))[2]


async def test_a_client_that_does_not_trust_us_is_named_once(world, caplog):
    for _ in range(2):
        _, writer, _ = await world.connect()
        with pytest.raises(ssl.SSLError):
            await writer.start_tls(ssl.create_default_context(), server_hostname=HOST)
        await world.settle()
    assert caplog.text.count("does not trust") == 1


async def test_everything_else_goes_inside(world):
    outer = await asyncio.start_server(world.door.serve, "127.0.0.1", 0)
    for start in (b"GET /health HTTP/1.1\r\n\r\n", b"\x16\x03\x01", b"C"):
        reader, writer = await asyncio.open_connection(*outer.sockets[0].getsockname())
        writer.write(start)
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 2) == b"plain:" + start


def test_duplicate_content_lengths_that_disagree_are_malformed():
    bodies = []
    f = Follower(lambda first, lines: (lines, True), bodies.append, lambda: None)
    data = (b"POST / HTTP/1.1\r\nContent-Length: 5\r\nContent-Length: 11\r\n\r\n"
            b"hello worldGET /next HTTP/1.1\r\n\r\n")
    out = f.feed(data)
    assert out == data                       # the bytes pass either way
    assert f.broken is not None             # but parsing must refuse, not pick the last
    assert bodies == []


def test_a_chunked_request_keeps_its_framing():
    bodies, ends = [], []
    f = Follower(lambda first, lines: ([b"X: 1", *lines], True), bodies.append, lambda: ends.append(1))
    request = b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n3;x=1\r\nabc\r\n0\r\nT: 1\r\n\r\n"
    out = b"".join(f.feed(request[i:i + 1]) for i in range(len(request))) + f.feed(b"GET / HTTP/1.1\r\n\r\n")
    assert out == (request + b"GET / HTTP/1.1\r\n\r\n").replace(b"HTTP/1.1\r\n", b"HTTP/1.1\r\nX: 1\r\n")
    assert b"".join(bodies) == b"abc" and len(ends) == 2 and not f.broken


# ── Delivery ──────────────────────────────────────────────────────────

def record(name, text="text"):
    return {"session_id": name, "text": text}


async def test_records_wait_for_the_daemon(monkeypatch):
    taken, state = [], {"error": ConnectionError()}
    pauses = []
    real = asyncio.sleep

    async def sleep(seconds):
        pauses.append(seconds)
        await real(0)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def call(tool, args, timeout):
        assert tool == "outbox_put"
        if state["error"] and args["session_id"] != "fine":
            raise state["error"]
        taken.append(args["session_id"])
    delivery = Delivery(call)
    task = asyncio.create_task(delivery.run())
    delivery.put(record("a"))
    delivery.put(record("b"))
    for _ in range(40):
        await real(0)
    assert not taken and len(delivery) == 2 and pauses[:6] == [2, 4, 8, 16, 32, 60]
    state["error"] = None
    for _ in range(10):
        await real(0)
    assert taken == ["a", "b"] and len(delivery) == 0 and delivery.given == 2
    state["error"] = IPCToolError("bad", "invalid")  # it will never be taken
    delivery.put(record("c"))
    delivery.put(record("fine"))
    for _ in range(10):
        await real(0)
    assert taken[-1] == "fine" and delivery.dropped == 1
    task.cancel()


def test_the_oldest_give_way_when_too_much_waits():
    delivery = Delivery(None, limit=100)
    for name in "abc":
        delivery.put(record(name, "x" * 40))
    assert [r["session_id"] for r in delivery._waiting] == ["b", "c"] and delivery.dropped == 1
    delivery.put(record("huge", "x" * 500))
    assert [r["session_id"] for r in delivery._waiting] == ["huge"]


# ── The certificate ───────────────────────────────────────────────────

def test_the_certificate_is_good_for_one_name_only(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    authority, server = claude_certificate(tmp_path)
    ca = x509.load_pem_x509_certificate(authority.read_bytes())
    limits = ca.extensions.get_extension_for_class(x509.NameConstraints)
    assert limits.critical and limits.value.permitted_subtrees == [x509.DNSName(HOST)]
    assert stat.S_IMODE(server.stat().st_mode) == 0o600
    # The authority's own key is nowhere: nobody can sign a second certificate.
    keys = [p for p in tmp_path.rglob("*") if p.is_file() and b"PRIVATE KEY" in p.read_bytes()]
    assert keys == [server]
    assert load_pem_private_key(server.read_bytes(), None).public_key() != ca.public_key()
    before = server.read_bytes()
    assert claude_certificate(tmp_path) == (authority, server) and server.read_bytes() == before
    authority.unlink()
    claude_certificate(tmp_path)
    assert server.read_bytes() != before
