# SPDX-License-Identifier: FSL-1.1-MIT
"""IPC Connection Pool — persistent connections to daemon socket.

Latency: 2ms → 0.1ms per call.
Transparent reconnection on failure.
"""
import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from mnemostroma.ipc_channel import open_channel

logger = logging.getLogger("mnemostroma.ipc_pool")

_msg_id: int = 0


def _next_id() -> int:
    global _msg_id
    _msg_id += 1
    return _msg_id


class _IPCConn:
    """A single persistent Unix-socket connection to the daemon."""

    def __init__(self, path: str):
        self._path   = path
        self._reader: asyncio.StreamReader | None  = None
        self._writer: asyncio.StreamWriter | None  = None
        self._lock   = asyncio.Lock()

    async def connect(self) -> None:
        self._reader, self._writer = await open_channel(self._path)
        logger.debug(f"IPC connected: {self._path}")

    @property
    def alive(self) -> bool:
        # at_eof(): the daemon hung up (restart) while the connection sat idle in the pool.
        return (
            self._writer is not None and self._reader is not None
            and not self._writer.is_closing() and not self._reader.at_eof()
        )

    async def call(self, tool: str, args: dict) -> Any:
        async with self._lock:
            msg_id = _next_id()
            payload = json.dumps(
                {"id": msg_id, "tool": tool, "args": args},
                ensure_ascii=False,
            )
            try:
                if not self.alive:
                    await self.close()
                    await self.connect()
                writer, reader = self._writer, self._reader
                if writer is None or reader is None:
                    raise ConnectionError("IPC connection unavailable after connect()")
                writer.write((payload + "\n").encode())
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            except TimeoutError:
                # Request was sent but response never arrived — protocol is desynced.
                # Must close so the pool does not reuse this connection.
                await self.close()
                raise ConnectionError("Daemon response timeout — IPC connection reset")
            except (ConnectionError, OSError) as exc:
                await self.close()
                raise ConnectionError(f"IPC transport error: {exc}") from exc
            except BaseException:
                # Cancelled, or a reply over the limit: the rest of it is still to come and
                # the next caller must not get it.
                self._abort()
                raise
            if not line:
                # Daemon closed the connection cleanly — mark it dead.
                await self.close()
                raise ConnectionError("Daemon closed connection")
            resp = json.loads(line.decode())
            if resp.get("id") not in (msg_id, None):  # None: the daemon could not read the request
                await self.close()
                raise ConnectionError("IPC reply to another request — connection reset")
            if "error" in resp:
                raise RuntimeError(resp["error"])
            return resp.get("result")

    def _abort(self) -> None:
        if self._writer:
            self._writer.transport.abort()
        self._writer = self._reader = None

    async def close(self) -> None:
        if self._writer:
            self._writer.close()
            # The peer may already be gone; the connection is discarded anyway.
            with contextlib.suppress(OSError):
                await self._writer.wait_closed()
            self._writer = None
            self._reader = None


class IPCPool:
    """A pool of N persistent connections to the daemon IPC socket.

    Usage:
        pool = IPCPool("~/.mnemostroma/daemon.sock", size=4)
        await pool.start()
        result = await pool.call("daemon_status", {})
        await pool.stop()
    """

    def __init__(self, socket_path: str, size: int = 4):
        self._path = str(Path(socket_path).expanduser())
        self._size = size
        self._pool: asyncio.Queue[_IPCConn] = asyncio.Queue(maxsize=size)
        self._started = False
        self._start_lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            conns = []
            try:
                for _ in range(self._size):
                    conn = _IPCConn(self._path)
                    await conn.connect()
                    conns.append(conn)
                # Ensure queue is clear before filling
                while not self._pool.empty():
                    self._pool.get_nowait()
                for conn in conns:
                    await self._pool.put(conn)
                self._started = True
                logger.info(f"IPCPool: {self._size} connections → {self._path}")
            except Exception as e:
                for conn in conns:
                    try:
                        await conn.close()
                    except (OSError, RuntimeError) as close_err:
                        logger.debug("IPCPool: close after failed start: %r", close_err)
                raise e

    async def stop(self) -> None:
        while not self._pool.empty():
            conn = self._pool.get_nowait()
            await conn.close()
        self._started = False

    async def call(self, tool: str, args: dict) -> Any:
        if not self._started:
            await self.start()
        conn = await self._pool.get()
        try:
            return await conn.call(tool, args)
        finally:
            await self._pool.put(conn)
