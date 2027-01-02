# SPDX-License-Identifier: FSL-1.1-MIT
"""Keeps Claude Code connected while the proxy on port 8767 is down.

Claude Code is told to use that port and has no other way out. When the proxy is gone,
this program takes the port and joins Claude Code to the address it asks for: the same
Anthropic, still encrypted, not recorded. When the proxy is back, it gets the port back.

It must outlive a broken installation, so it uses nothing but the standard library, and
loads all of it at the start.

"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from mnemostroma.instance_lock import InstanceLock

logger = logging.getLogger("mnemostroma.direct_line")

HOST = "api.anthropic.com"
_HOME = Path.home() / ".mnemostroma"
_READ = 64 * 1024
_LONGEST_HEAD = 16 * 1024
_CONNECT_SEC = 15
_QUIET_SEC = 600  # with one side closed: no word from the other for so long, and it is over
_LOOK_SEC = 0.25
_PATIENCE_SEC = 6  # a restart takes less, and Claude Code tries again by itself
_STEADY_SEC = 30  # a proxy that lives shorter has not recovered
_STATE = json.dumps({"status": "direct", "error": "the proxy is down, Claude Code is not recorded"}).encode()


def proxy_lock(home: Path, port: int) -> InstanceLock:
    """Held by the proxy while it works."""
    return InstanceLock(home / f"proxy-{port}.lock")


def listening_socket(port: int) -> socket.socket:
    """The proxy and this program may hold the port together for a moment."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform != "win32":  # on Windows the option would allow stealing the port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.close()
        raise
    return sock


async def until_quiet(ways: Sequence[asyncio.Future], heard: Callable[[], float]) -> None:
    """Wait for the side that is still open, as long as it is heard. ``heard``: when it last was."""
    since = time.monotonic()
    left = {way for way in ways if not way.done()}
    while left and (rest := max(since, heard()) + _QUIET_SEC - time.monotonic()) > 0:
        _, left = await asyncio.wait(left, timeout=rest)


class Line:
    """Joins connections while it is open; hands them over when it is not."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._server: asyncio.Server | None = None
        self._joined: set[asyncio.Task | None] = set()  # asyncio lets go of a task whose client has closed

    @property
    def open(self) -> bool:
        return self._server is not None

    async def take(self) -> bool:
        try:
            self._server = await asyncio.start_server(self._serve, sock=listening_socket(self._port))
        except OSError as e:
            logger.warning("port %d cannot be taken: %s", self._port, e)
        return self.open

    def give_back(self) -> None:
        if self._server:
            self._server.close()  # connections that are open stay
            self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        there: asyncio.StreamWriter | None = None
        task = asyncio.current_task()
        self._joined.add(task)
        try:
            async with asyncio.timeout(_CONNECT_SEC):
                start = await reader.read(_READ)
                while start and b"\r\n\r\n" not in start and len(start) < _LONGEST_HEAD:
                    more = await reader.read(_READ)
                    if not more:
                        return
                    start += more
            head, end, rest = start.partition(b"\r\n\r\n")
            if not end or not head.startswith(b"CONNECT "):
                await _answer(writer, b"503 Service Unavailable", _STATE)
                return
            host, _, port = head.split(b" ")[1].decode("latin-1").rpartition(":")
            host = host.strip("[]").lower()
            try:
                there_reader, there = await asyncio.wait_for(
                    asyncio.open_connection(host, int(port)), _CONNECT_SEC)
            except (OSError, TimeoutError, ValueError) as e:
                logger.warning("%s is not reachable: %s", host, type(e).__name__)
                await _answer(writer, b"502 Bad Gateway", b"")
                return
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            there.write(rest)
            await self._join(reader, writer, there_reader, there, recorded=host == HOST and port == "443")
        except (OSError, TimeoutError) as e:
            logger.debug("connection ended: %s", type(e).__name__)
        finally:
            for side in (there, writer):
                if side:
                    side.close()
            self._joined.discard(task)

    async def _join(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        there_reader: asyncio.StreamReader, there: asyncio.StreamWriter, recorded: bool,
    ) -> None:
        """``recorded``: a connection the proxy would record, so it must not outlast this line."""
        answered, heard = False, 0.0

        async def out() -> bool:
            nonlocal answered, heard
            while data := await reader.read(_READ):
                heard = time.monotonic()
                if recorded and answered and not self.open:
                    return False  # a new request: Claude Code repeats it through the proxy
                answered = False
                there.write(data)
                await there.drain()
            there.write_eof()
            return True

        async def back() -> bool:
            nonlocal answered, heard
            while data := await there_reader.read(_READ):
                answered, heard = True, time.monotonic()
                writer.write(data)
                await writer.drain()
            writer.write_eof()
            return True

        ways = [asyncio.ensure_future(out()), asyncio.ensure_future(back())]
        try:
            done, _ = await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
            if all(not way.exception() and way.result() for way in done):
                await until_quiet(ways, lambda: heard)
        finally:
            for way in ways:
                way.cancel()
            await asyncio.gather(*ways, return_exceptions=True)


async def _answer(writer: asyncio.StreamWriter, status: bytes, body: bytes) -> None:
    writer.write(b"HTTP/1.1 %b\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%b"
                 % (status, len(body), body))
    await writer.drain()


class Keeper:
    """Decides who has the port."""

    def __init__(
        self, line: Line, needed: Callable[[], bool], proxy_works: Callable[[], bool],
        port_answers: Callable[[], Awaitable[bool]], tell: Callable[[str], None],
    ) -> None:
        self._line, self._needed, self._proxy_works = line, needed, proxy_works
        self._port_answers, self._tell = port_answers, tell
        self._down_since: float | None = None
        self._works_since: float | None = None
        self._used = False  # conversations opened before `claude off` still come to this port
        self._outage = False  # until the proxy has worked for a while

    async def look(self, now: float) -> None:
        self._used = self._used or self._needed()
        if self._proxy_works():
            self._line.give_back()
            self._down_since = None
            if self._works_since is None:
                self._works_since = now
            if self._outage and now - self._works_since >= _STEADY_SEC:
                self._outage = False
                self._tell("The proxy works again, Claude Code is recorded.")
            return
        self._works_since = None
        if self._line.open:
            return
        if not self._used or await self._port_answers():
            self._down_since = None
            return
        if self._down_since is None:
            self._down_since = now
        if (self._outage or now - self._down_since >= _PATIENCE_SEC) and await self._line.take():
            if not self._outage:
                self._outage = True
                self._tell("The proxy is down. Claude Code is connected directly and is NOT recorded.")


async def _answers(port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
    except OSError:  # a timeout is one too: then try again, the port may be taken
        return False
    writer.close()
    return True


def _tell(text: str) -> None:
    logger.warning(text)
    if sys.platform == "darwin":
        command = ["osascript", "-e", f'display notification "{text}" with title "Mnemostroma"']
    else:
        command = ["notify-send", "--app-name=Mnemostroma", "Mnemostroma", text]
    if shutil.which(command[0]):
        with contextlib.suppress(OSError):
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def is_direct(port: int = 8767) -> bool:
    """Is Claude Code served by this program right now?"""
    try:
        with socket.create_connection(("127.0.0.1", port), 2) as sock:
            sock.settimeout(2)
            sock.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            answer = b""
            while data := sock.recv(4096):
                answer += data
    except OSError:
        return False
    return answer.endswith(_STATE)


async def run(port: int = 8767) -> None:
    logging.basicConfig(level=logging.INFO)
    own = InstanceLock(_HOME / f"direct-{port}.lock")
    if not own.acquire():
        logger.info("another direct line is running")
        return
    HOST.encode("idna")  # loads the codec that every connection by name needs
    with contextlib.suppress(OSError):
        await asyncio.get_running_loop().getaddrinfo("127.0.0.1", port)
    works, sent_here = proxy_lock(_HOME, port), _HOME / "claude_settings_before.json"
    keeper = Keeper(Line(port), sent_here.exists, lambda: works.holder() is not None, lambda: _answers(port), _tell)
    logger.info("Direct line for Claude Code is ready, port %d belongs to the proxy", port)
    while True:
        await keeper.look(time.monotonic())
        await asyncio.sleep(_LOOK_SEC)


if __name__ == "__main__":
    asyncio.run(run(int(sys.argv[1]) if len(sys.argv) > 1 else 8767))
