# SPDX-License-Identifier: FSL-1.1-MIT
"""The door on port 8767: Claude Code reaches Anthropic through it, and is recorded.

Claude Code is told to use an HTTP proxy. Its connections to api.anthropic.com are opened
here with a certificate only Claude Code trusts and go on to the real, verified server;
connections to any other host pass closed. Bytes are handed on at once and a copy of them
is read: nothing that goes wrong with the copy may touch the connection.

"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import time
import zlib
from collections import deque
from collections.abc import Callable
from typing import Any

from mnemostroma.core.tasks import spawn
from mnemostroma.integration.claude_capture import Answer, Capture, Record, Turn
from mnemostroma.integration.common import IPCToolError
from mnemostroma.integration.direct_line import until_quiet
from mnemostroma.integration.http1 import Follower

logger = logging.getLogger("mnemostroma.claude_tunnel")

HOST = "api.anthropic.com"
_READ = 64 * 1024
_LONGEST_HEAD = 16 * 1024
_CONNECT_SEC = 15
_LONGEST_BODY = 64 * 1024 * 1024
_IPC_SEC = 10
_LONGEST_PAUSE_SEC = 60


class Delivery:
    """Gives records to the daemon one by one; keeps them while it is away."""

    def __init__(self, call: Callable[..., Any], limit: int = 20 * 1024 * 1024) -> None:
        self._call, self._limit = call, limit
        self._waiting: deque[Record] = deque()
        self._size = 0
        self._news = asyncio.Event()
        self.given = self.dropped = 0

    def __len__(self) -> int:
        return len(self._waiting)

    def put(self, record: Record) -> None:
        self._waiting.append(record)
        self._size += len(record["text"])
        while self._size > self._limit and len(self._waiting) > 1:
            self._size -= len(self._waiting.popleft()["text"])
            self.dropped += 1
            if self.dropped == 1:
                logger.warning("the daemon is away for long, the oldest records are dropped")
        self._news.set()

    async def run(self) -> None:
        pause = 1
        while True:
            while self._waiting:
                record = self._waiting[0]
                try:
                    await self._call("outbox_put", record, timeout=_IPC_SEC)
                except IPCToolError as e:  # the daemon is there and will never take this one
                    self.dropped += 1
                    logger.warning("the daemon refused a record: %s", e.code)
                    self._remove(record)
                    continue
                except Exception as e:
                    if pause == 1:
                        logger.info("the daemon does not take records yet: %s", type(e).__name__)
                    pause = min(pause * 2, _LONGEST_PAUSE_SEC)
                    await asyncio.sleep(pause)
                    continue
                pause = 1
                self._remove(record)
                self.given += 1
            self._news.clear()
            await self._news.wait()

    def _remove(self, record: Record) -> None:
        if self._waiting and self._waiting[0] is record:  # else dropped meanwhile
            self._waiting.popleft()
            self._size -= len(record["text"])


class _Asked:
    """A request on its way, until its answer has ended."""

    def __init__(self, method: bytes, headers: dict[str, str] | None) -> None:
        self.method, self.headers = method, headers  # no headers: not a conversation
        self.body = bytearray()
        self.turn: asyncio.Future[Turn | None] | None = None


class Recorder:
    """Reads the copy of one connection to Anthropic."""

    def __init__(self, door: Door) -> None:
        self._door = door
        self._asked: deque[_Asked] = deque()
        self._sending: _Asked | None = None
        self._answer: Answer | None = None
        self._unpack: Any = None
        self._good = False
        self._requests = Follower(self._request_head, self._request_body, self._request_end)
        self._answers = Follower(self._answer_head, self._answer_body, self._answer_end, until_close=True)
        self._lost = False

    def request(self, data: bytes) -> bytes:
        """The bytes to send on."""
        data = self._requests.feed(data)
        self._check(self._requests.broken)
        return data

    def answer(self, data: bytes) -> None:
        self._answers.feed(data)
        self._check(self._answers.broken)

    def closed(self) -> None:
        with contextlib.suppress(Exception):
            if not self._lost:
                self._answers.closed()
            if self._asked:  # cut off in the middle, or no longer followed
                self._finish(cut=True)

    def _check(self, error: Exception | None) -> None:
        if error and not self._lost:
            self._lost = True
            self._door.unreadable("connection", error)

    # ── Requests ──────────────────────────────────────────────────────

    def _request_head(self, first: bytes, lines: list[bytes]) -> tuple[list[bytes], bool]:
        if not first.endswith((b" HTTP/1.1", b" HTTP/1.0")):
            raise ValueError("not HTTP/1")
        method, _, rest = first.partition(b" ")
        path = rest.split(b" ")[0].split(b"?")[0]
        headers = {}
        for index, line in enumerate(lines):
            name, _, value = line.partition(b":")
            key = name.strip().lower().decode("latin-1")
            if key == "accept-encoding":  # what cannot be unpacked here must not be sent
                lines[index] = name + b": gzip"
            if key.startswith("x-claude-code-") or key == "user-agent":
                headers[key] = value.strip().decode("latin-1")
        talk = method == b"POST" and path == b"/v1/messages"
        self._door.requests += talk
        self._sending = _Asked(method, headers if talk else None)
        self._asked.append(self._sending)
        return lines, True

    def _request_body(self, data: bytes) -> None:
        asked = self._sending
        if asked and asked.headers is not None:
            asked.body += data
            if len(asked.body) > _LONGEST_BODY:
                asked.headers = None
                asked.body.clear()

    def _request_end(self) -> None:
        asked, self._sending = self._sending, None
        if asked and asked.headers is not None:
            asked.turn = asyncio.ensure_future(self._door.take(asked.headers, bytes(asked.body)))
            asked.body.clear()

    # ── Answers ───────────────────────────────────────────────────────

    def _answer_head(self, first: bytes, lines: list[bytes]) -> tuple[list[bytes], bool]:
        status = int(first.split(b" ")[1])
        if status == 101:
            raise ValueError("no longer HTTP")
        if status < 200:
            self._good = False
            return lines, False
        asked = self._asked[0]
        self._good = True
        self._answer = self._unpack = None
        headers = dict(line.lower().split(b":", 1) for line in lines if b":" in line)
        if asked.turn is not None and status == 200:
            encoding = headers.get(b"content-encoding", b"identity").strip()
            if encoding in (b"gzip", b"deflate"):
                self._unpack = zlib.decompressobj(47 if encoding == b"gzip" else 15)
            elif encoding != b"identity":
                raise ValueError("unknown encoding")
            self._answer = Answer(stream=b"event-stream" in headers.get(b"content-type", b""))
        return lines, asked.method != b"HEAD" and status not in (204, 304)

    def _answer_body(self, data: bytes) -> None:
        if self._answer:
            self._answer.feed(self._unpack.decompress(data) if self._unpack else data)

    def _answer_end(self) -> None:
        if self._good:
            self._finish(cut=False)

    def _finish(self, cut: bool) -> None:
        asked, answer, self._answer = self._asked.popleft(), self._answer, None
        if cut and answer is None:  # stopped before the first word
            answer = Answer(stream=True)
        if asked.turn is not None and answer is not None:
            spawn(self._door.answered(asked.turn, answer, cut), "claude_answer")


class Door:
    def __init__(
        self,
        capture: Capture | None,
        certificate: ssl.SSLContext,
        inside: tuple[str, int],
        upstream: tuple[str, int, ssl.SSLContext] | None = None,
    ) -> None:
        """``inside`` is where everything that is not CONNECT goes."""
        self._capture, self._certificate, self._inside = capture, certificate, inside
        self._upstream = upstream or (HOST, 443, _verified())
        self._turn = asyncio.Lock()  # requests of one conversation are taken in their order
        self._certificate_refused = False
        self._joined: set[asyncio.Task | None] = set()  # asyncio lets go of a task whose client has closed
        self.requests = self.unparsed = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._joined.add(task)
        try:
            start = await reader.read(_READ)
            while start and len(start) < 8 and b"CONNECT ".startswith(start):
                more = await reader.read(_READ)
                if not more:
                    break
                start += more
            if start.startswith(b"CONNECT "):
                await self._connect(start, reader, writer)
            elif start:
                there = await asyncio.open_connection(*self._inside)
                there[1].write(start)
                await _join(reader, writer, *there)
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as e:
            logger.debug("connection ended: %s", type(e).__name__)
        finally:
            try:
                await _close(writer)
            finally:
                self._joined.discard(task)

    async def _connect(self, start: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while b"\r\n\r\n" not in start:
            more = await reader.read(_READ)
            if not more or len(start) > _LONGEST_HEAD:
                return
            start += more
        address = start.split(b" ")[1].decode("latin-1")
        host, _, port = address.rpartition(":")
        host = host.strip("[]").lower()
        ours = self._capture is not None and host == HOST and port == "443"
        try:
            if ours:
                name, number, context = self._upstream
                there = await asyncio.wait_for(
                    asyncio.open_connection(name, number, ssl=context, server_hostname=HOST), _CONNECT_SEC)
            else:
                there = await asyncio.wait_for(asyncio.open_connection(host, int(port)), _CONNECT_SEC)
        except (OSError, TimeoutError, ValueError) as e:
            if ours:
                logger.warning("Anthropic is not reachable: %s", type(e).__name__)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            if not ours:
                await _join(reader, writer, *there)
                return
            try:
                await writer.start_tls(self._certificate)
            except OSError:
                if not self._certificate_refused:
                    self._certificate_refused = True
                    logger.warning("a program does not trust the certificate for %s", HOST)
                return
            recorder = Recorder(self)
            try:
                await _join(reader, writer, *there, request=recorder.request, answer=recorder.answer)
            finally:
                recorder.closed()
        finally:
            await _close(there[1])

    @property
    def seen(self) -> dict[str, int]:
        """What became of the requests. Those in no group are still being read, or were lost."""
        return dict(self._capture.seen) if self._capture else {}

    async def take(self, headers: dict[str, str], body: bytes) -> Turn | None:
        async with self._turn:
            try:
                parsed = await asyncio.to_thread(json.loads, body)
                return self._capture.request(headers, parsed)
            except Exception as e:
                self.unreadable("request", e)
                return None

    async def answered(self, turn: asyncio.Future[Turn | None], answer: Answer, cut: bool) -> None:
        taken = await turn
        if taken is None:
            return
        try:
            content = answer.content()
            if answer.odd and not cut:
                self.unreadable("answer", answer.odd)
            taken.answered(content, None if cut else answer.stop_reason)
        except Exception as e:
            self.unreadable("answer", e)

    def unreadable(self, what: str, error: Exception) -> None:
        self.unparsed += 1
        if self.unparsed == 1:
            logger.warning("the form of Claude Code's %s is unknown: %s", what, type(error).__name__)


def _verified() -> ssl.SSLContext:
    import certifi
    context = ssl.create_default_context(cafile=certifi.where())
    context.set_alpn_protocols(["http/1.1"])
    return context


async def _join(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    there_reader: asyncio.StreamReader, there_writer: asyncio.StreamWriter,
    request: Callable[[bytes], bytes] | None = None, answer: Callable[[bytes], None] | None = None,
) -> None:
    """Pass bytes both ways until both sides, or a closed one that cannot say so, are done."""
    heard = 0.0

    async def out() -> None:
        nonlocal heard
        while data := await reader.read(_READ):
            heard = time.monotonic()
            there_writer.write(request(data) if request else data)
            await there_writer.drain()
        if there_writer.can_write_eof():
            there_writer.write_eof()

    async def back() -> None:
        nonlocal heard
        while data := await there_reader.read(_READ):
            heard = time.monotonic()
            writer.write(data)
            if answer:
                answer(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    ways = [asyncio.ensure_future(out()), asyncio.ensure_future(back())]
    try:
        done, _ = await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
        half_open = there_writer.can_write_eof() and writer.can_write_eof()
        if half_open and not any(way.exception() for way in done):
            await until_quiet(ways, lambda: heard)
    finally:
        for way in ways:
            way.cancel()
        await asyncio.gather(*ways, return_exceptions=True)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), 2)
