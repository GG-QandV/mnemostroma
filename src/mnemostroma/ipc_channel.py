# SPDX-License-Identifier: FSL-1.1-MIT
"""The daemon's local channel: a Unix socket, or a named pipe on Windows."""
import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

PIPE_NAME = r"\\.\pipe\mnemostroma"
MAX_LINE = 16 * 1024 * 1024  # the asyncio default (64 KiB) is too small for tool arguments

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def open_channel(socket_path: str | Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the daemon; OSError if nobody listens."""
    if sys.platform != "win32":
        return await asyncio.open_unix_connection(str(socket_path), limit=MAX_LINE)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_LINE)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await loop.create_pipe_connection(lambda: protocol, PIPE_NAME)
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


async def listen(handler: Handler, socket_path: Path) -> Any:
    """Start serving; the result has close(). OSError if the channel is not available."""
    if sys.platform != "win32":
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        socket_path.unlink(missing_ok=True)
        return await asyncio.start_unix_server(handler, path=str(socket_path), limit=MAX_LINE)
    # asyncio.start_server() knows nothing about pipes; only the Proactor loop does.
    loop = asyncio.get_running_loop()

    def protocol() -> asyncio.StreamReaderProtocol:
        return asyncio.StreamReaderProtocol(asyncio.StreamReader(limit=MAX_LINE), handler)

    [server] = await loop.start_serving_pipe(protocol, PIPE_NAME)
    return server


def channel_exists(socket_path: Path) -> bool:
    """True once the daemon has created its channel."""
    if sys.platform != "win32":
        return socket_path.exists()
    import os
    try:
        return PIPE_NAME.rsplit("\\", 1)[-1] in os.listdir("\\\\.\\pipe\\")
    except OSError:
        return False
