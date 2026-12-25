# SPDX-License-Identifier: FSL-1.1-MIT
"""IPC server for Mnemostroma daemon.

Exposes a Unix socket (Linux/macOS) or Named Pipe (Windows) that accepts
newline-framed JSON-RPC requests and dispatches them to the conductor's
tool functions.

Protocol:
    → {"id": 1, "tool": "ctx_search", "args": {"tags": ["arch"]}}\n
    ← {"id": 1, "result": [...]}\n
    ← {"id": 1, "error": "message"}\n   (on failure)

All framing is \n-delimited. JSON escaping guarantees no embedded newlines.
No external dependencies — stdlib only.
"""
import asyncio
import contextlib
import json
import logging
import sys
import time as _time
from pathlib import Path
from typing import Any

from mnemostroma.integration.common import TOKEN, token_matches
from mnemostroma.tool_args import ToolArgumentError

logger = logging.getLogger("mnemostroma.ipc")


def _serialize(obj: Any) -> Any:
    """Convert SessionBrief / numpy types to JSON-safe dicts."""
    if isinstance(obj, list):
        return [_serialize(x) for x in obj]
    if hasattr(obj, "__dataclass_fields__"):
        import dataclasses
        d = dataclasses.asdict(obj)
        return {k: _serialize(v) for k, v in d.items()
                if k != "embedding"}  # skip raw vector
    try:
        import numpy as np
        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, (np.floating,)):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return None  # drop embeddings
    except ImportError:
        pass
    return obj

_MNEMO_DIR = Path.home() / ".mnemostroma"
SOCKET_PATH = _MNEMO_DIR / "daemon.sock"
PIPE_NAME = r"\\.\pipe\mnemostroma"
TCP_PORT = 8761  # fallback; 8762-8769 belong to the HTTP servers
_MAX_LINE = 1024 * 1024 * 16
_READY_FILE = _MNEMO_DIR / "daemon.ready"
_CLOSE_TIMEOUT = 3.0  # seconds for in-flight requests to finish on shutdown


class IPCServer:
    """Accepts tool calls from adapter processes over a local socket.

    Instantiated once in _run_daemon() after conductor.start().
    Owns no state beyond a reference to the conductor.
    """

    def __init__(self, conductor: Any) -> None:
        self._conductor = conductor
        self._server: asyncio.AbstractServer | None = None
        self._tcp_token: str | None = None  # set when serving over TCP
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}

    async def serve(self) -> None:
        """Start the socket server and run until cancelled."""
        try:
            if sys.platform == "win32":
                self._server = await asyncio.start_server(
                    self._handle_client, pipe=PIPE_NAME, limit=_MAX_LINE,
                )
                logger.info(f"IPC server listening on {PIPE_NAME}")
            else:
                SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
                SOCKET_PATH.unlink(missing_ok=True)
                self._server = await asyncio.start_unix_server(
                    self._handle_client, path=str(SOCKET_PATH), limit=_MAX_LINE,
                )
                logger.info(f"IPC server listening on {SOCKET_PATH}")
        except OSError as e:
            # Unlike the socket file, a TCP port is open to every local user: ask for the token.
            self._tcp_token = TOKEN
            self._server = await asyncio.start_server(
                self._handle_client, host="127.0.0.1", port=TCP_PORT, limit=_MAX_LINE,
            )
            logger.warning(f"IPC server listening on TCP 127.0.0.1:{TCP_PORT} (socket failed: {e})")

        # Signal readiness to _cmd_on() after bind, before serve_forever
        try:
            _READY_FILE.write_text(str(int(_time.time())))
        except OSError as e:
            logger.warning(f"daemon.ready not written: {e}")

        # Not serve_forever(): cancelled, it waits until every client hangs up, and the
        # proxy never does, so the daemon would ignore SIGTERM.
        try:
            await asyncio.Event().wait()  # until cancelled
        finally:
            await self._close()

    async def _close(self) -> None:
        """Stop accepting, hang up on clients, let running requests finish."""
        self._server.close()
        for writer in list(self._clients.values()):
            writer.close()  # an idle handler sees EOF and exits
        if self._clients:
            _, pending = await asyncio.wait(list(self._clients), timeout=_CLOSE_TIMEOUT)
            for task in pending:
                logger.warning("IPC request still running at shutdown, cancelled")
                writer = self._clients.get(task)
                if writer:
                    writer.transport.abort()  # the peer may not be reading its replies
                task.cancel()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        self._clients[task] = writer
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:  # over the stream limit: the framing is lost
                    writer.write(b'{"id": null, "error": "request too large"}\n')
                    await writer.drain()
                    break
                if not line:
                    break
                try:
                    msg = json.loads(line.decode())
                    if not isinstance(msg, dict) or not isinstance(msg.get("tool"), str):
                        raise ValueError("expected an object with a 'tool' string")
                except (ValueError, RecursionError) as e:  # includes bad UTF-8 and bad JSON
                    response = json.dumps({"id": None, "error": f"invalid JSON: {e}"})
                    writer.write((response + "\n").encode())
                    await writer.drain()
                    continue

                if self._tcp_token and not token_matches(msg.get("auth"), self._tcp_token):
                    writer.write(b'{"id": null, "error": "unauthorized"}\n')
                    await writer.drain()
                    break

                try:
                    result = await self._conductor.dispatch(
                        msg["tool"], msg.get("args", {})
                    )
                    response = json.dumps(
                        {"id": msg.get("id"), "result": _serialize(result)},
                        default=str, ensure_ascii=False,
                    )
                except KeyError as e:
                    response = json.dumps({
                        "id":    msg.get("id"),
                        "error": f"missing required argument: {e}",
                        "code":  "missing_arg",
                    })
                except ToolArgumentError as e:
                    response = json.dumps({
                        "id":    msg.get("id"),
                        "error": str(e),
                        "code":  "invalid_args",
                    })
                except ValueError as e:
                    response = json.dumps({
                        "id":    msg.get("id"),
                        "error": str(e),
                        "code":  "unknown_tool",
                    })
                except Exception as e:
                    logger.error(f"dispatch {msg.get('tool')!r}: {e}", exc_info=True)
                    # RuntimeError carries our own state messages; anything else stays in the log.
                    message = str(e) if isinstance(e, RuntimeError) else "internal error"
                    response = json.dumps({"id": msg.get("id"), "error": message})

                writer.write((response + "\n").encode())
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            # The client has usually disconnected already.
            with contextlib.suppress(OSError, RuntimeError):
                writer.close()
                await writer.wait_closed()
            self._clients.pop(task, None)
