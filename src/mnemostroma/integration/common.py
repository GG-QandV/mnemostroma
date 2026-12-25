# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import itertools
import json
import logging
import re
import os
import secrets
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger("mnemostroma.integration.common")

_MNEMO_DIR: Path = Path.home() / ".mnemostroma"
_SOCKET_PATH: Path = _MNEMO_DIR / "daemon.sock"
_PIPE_NAME: str = r"\\.\pipe\mnemostroma"

# Tokens paths
TOKEN_PATH: Path = _MNEMO_DIR / "sse_token"
OBSERVE_TOKEN_PATH: Path = _MNEMO_DIR / "observe_token"

# ── Auth & Token (Atomic loading) ──────────────────────────────────────

def atomic_token_loader(token_path: Path, token_name: str) -> str:
    """Atomasically load or create a security token to prevent race conditions.
    
    Uses tempfile + rename pattern and safe file permissions.
    """
    _MNEMO_DIR.mkdir(parents=True, exist_ok=True)
    if not token_path.exists():
        token: str = secrets.token_urlsafe(32)
        tmp_path: Path = token_path.with_name(f"{token_path.name}.tmp")
        try:
            tmp_path.write_text(token, encoding="utf-8")
            tmp_path.chmod(0o600)
            os.replace(str(tmp_path), str(token_path))
            logger.info(f"Generated new {token_name} in {token_path}")
            return token
        except Exception as e:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as cleanup_err:
                    logger.warning("failed to remove temp token file %s: %s", tmp_path, cleanup_err)
            raise RuntimeError(f"Failed to write token file {token_path}: {e}") from e
    return token_path.read_text(encoding="utf-8").strip()

TOKEN: str = atomic_token_loader(TOKEN_PATH, "SSE/HTTP token")
OBSERVE_TOKEN: str = atomic_token_loader(OBSERVE_TOKEN_PATH, "observe token")

# ── Host Normalization & Localhost Checks ──────────────────────────────

def normalize_host(host: str) -> str:
    """Normalize IPv4-mapped IPv6 address (e.g. ::ffff:127.0.0.1 -> 127.0.0.1)."""
    if host and host.startswith("::ffff:"):
        return host[7:]
    return host or ""

def check_localhost(request: Request) -> bool:
    """Safely check if the request originates from localhost, supporting IPv6 loopback."""
    client = request.client
    if not client:
        return False
    host: str = normalize_host(client.host)
    return host in ("127.0.0.1", "localhost", "::1")

# ── Local owner guard ──────────────────────────────────────────────────
# The loopback address alone proves nothing: web pages in the owner's browser
# reach it, and so does every request a tunnel forwards from the internet.
EXTENSION_ORIGIN_REGEX = r"^(chrome|moz|safari-web)-extension://.+$"
# Browser origins allowed to read responses: extensions and local tools.
LOCAL_CORS_ORIGIN_REGEX = (
    r"^((chrome|moz|safari-web)-extension://.+|https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?)$"
)
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_FORWARDING_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip",
                       "cf-connecting-ip", "forwarded")

def is_local_owner_request(headers: Any) -> bool:
    """True only for a direct local call: extension, tray, CLI — not a web page or tunnel."""
    if not is_direct_local_request(headers):
        return False
    origin = headers.get("origin")
    return origin is None or re.match(EXTENSION_ORIGIN_REGEX, origin) is not None


def is_direct_local_request(headers: Any) -> bool:
    """True for a call to a local address that no tunnel has forwarded."""
    return (_host_name(headers) in _LOCAL_HOSTS
            and not any(headers.get(h) for h in _FORWARDING_HEADERS))


def _host_name(headers: Any) -> str:
    host = headers.get("host", "").lower()
    return host if host.endswith("]") else host.rsplit(":", 1)[0]


def _host_allowed(name: str) -> bool:
    """Local names, IP literals (no DNS, so no rebinding), our tunnels, MNEMO_ALLOWED_HOSTS."""
    if name in _LOCAL_HOSTS:
        return True
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        pass
    from mnemostroma.integration.tunnel.state import known_tunnel_hosts
    extra = os.getenv("MNEMO_ALLOWED_HOSTS", "").lower().split(",")
    return bool(name) and (name in known_tunnel_hosts() or name in [h.strip() for h in extra])


class HostGuardMiddleware:
    """Reject a Host that is neither local nor our own tunnel (DNS rebinding)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not _host_allowed(_host_name(Headers(scope=scope))):
            logger.warning("request refused: unknown Host; add it to MNEMO_ALLOWED_HOSTS if it is yours")
            await Response("Forbidden host", status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


class LocalOwnerMiddleware:
    """Reject everything that is not a direct local call. Must be the outermost layer."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not is_local_owner_request(Headers(scope=scope)):
            await Response("Forbidden", status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# ── Private Network Access (PNA) Middleware ────────────────────────────

class PrivateNetworkAccessMiddleware(BaseHTTPMiddleware):
    """Starlette middleware handling W3C Private Network Access (PNA) preflight queries."""
    
    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        # PNA Preflight is an OPTIONS request with special headers
        if request.method == "OPTIONS":
            origin: str = request.headers.get("origin", "")
            # Other origins fall through to CORSMiddleware, which refuses them.
            if ("access-control-request-private-network" in request.headers
                    and re.match(LOCAL_CORS_ORIGIN_REGEX, origin)):
                response = Response(
                    content="",
                    status_code=200,
                    headers={
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Methods": request.headers.get("access-control-request-method", "GET, POST, OPTIONS, DELETE"),
                        "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", "*"),
                        "Access-Control-Allow-Private-Network": "true",
                        "Access-Control-Max-Age": "86400",
                    }
                )
                return response
        
        response: Response = await call_next(request)
        if "origin" in request.headers:
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response

# ── Shared request / result shaping ────────────────────────────────────

def observe_fields(data: Any) -> tuple[str | None, str | None]:
    """(session_id, text) from an /observe body; None for anything not a string."""
    if not isinstance(data, dict):
        return None, None
    session_id, text = data.get("session_id"), data.get("text")
    return (
        session_id if isinstance(session_id, str) else None,
        text if isinstance(text, str) else None,
    )


def tool_failure(exc: Exception) -> RuntimeError:
    """What an MCP client may see. Raising it makes the SDK set isError."""
    safe = isinstance(exc, (ValueError, RuntimeError, ConnectionError, TimeoutError))
    if isinstance(exc, KeyError):
        message = f"missing required argument: {exc}"
    else:
        message = str(exc) if safe else "internal error"
    return RuntimeError(json.dumps({"error": message}, ensure_ascii=False))


def tool_result_text(result: Any) -> str:
    """JSON text of a tool result; an {"error": ...} result is raised as a failure."""
    text = json.dumps(
        result if isinstance(result, (dict, list)) else {"result": result},
        default=str,
        ensure_ascii=False,
    )
    if isinstance(result, dict) and "error" in result:
        raise RuntimeError(text)
    return text


# ── IPC Client with Timeouts ───────────────────────────────────────────

_msg_id_counter = itertools.count(1)

def _next_id() -> int:
    return next(_msg_id_counter)

_IPC_TCP_PORT: int = 8761  # same as ipc_server.TCP_PORT; 8767 is the proxy

def _unix_socket_available() -> bool:
    """AF_UNIX is available starting from Windows 10 Build 17063."""
    if sys.platform != "win32":
        return True
    try:
        import socket
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.close()
        return True
    except (AttributeError, OSError):
        return False

if sys.platform == "win32":
    async def _open_pipe() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Open Windows Named Pipe connection using Proactor loop."""
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=1024 * 1024 * 16)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.create_pipe_connection(
            lambda: protocol,
            _PIPE_NAME,
        )
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        return reader, writer

class IPCToolError(RuntimeError):
    """An error reply from the daemon; `code` is set for caller mistakes."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def token_matches(supplied: str | None, expected: str | None) -> bool:
    """Constant-time comparison; an empty token never matches."""
    if not supplied or not expected:
        return False
    return hmac.compare_digest(supplied.encode(), expected.encode())


def link_token(token: str | None) -> str:
    """The key that goes into a URL instead of the token itself.

    URLs end up in histories, proxies and logs. A leaked link key opens only this
    route: it is refused as a header and does not reveal the token.
    """
    if not token:
        return ""
    digest = hmac.new(token.encode(), b"mnemostroma link key v1", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def query_has_token(request: Request, expected: str, *names: str) -> bool:
    """A URL may carry the link key; the token itself only in a direct local call."""
    accepted = [link_token(expected)]
    if is_direct_local_request(request.headers):
        accepted.append(expected)
    return any([token_matches(request.query_params.get(name), value)
                for name in names for value in accepted])


def without_token_params(query: str) -> str:
    """The query string without our credentials, for forwarding to another service."""
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k not in ("token", "api_key")]
    return urlencode(kept)


def request_has_token(request: Request, expected: str, *query_params: str) -> bool:
    """True if the request is authorised: Bearer, api-key header or a query parameter."""
    scheme, _, bearer = request.headers.get("Authorization", "").partition(" ")
    supplied = [bearer if scheme.lower() == "bearer" else "", request.headers.get("api-key", "")]
    in_header = any([token_matches(value, expected) for value in supplied])
    return in_header or query_has_token(request, expected, *query_params)


async def safe_ipc_call(tool: str, args: dict[str, Any], timeout: float = 5.0) -> Any:
    """Send one request to the daemon IPC socket/pipe, with explicit timeout.
    
    Returns Any to accommodate diverse dynamic JSON return types.
    """
    reader = None
    writer = None
    use_tcp = sys.platform == "win32" and not _unix_socket_available()

    if use_tcp:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", _IPC_TCP_PORT, limit=1024 * 1024 * 16)
        except OSError as e:
            raise ConnectionError(
                f"Mnemostroma daemon not running (TCP fallback failed): {e}\n"
                "Start with: mnemostroma start"
            ) from e
    elif sys.platform == "win32":
        try:
            reader, writer = await _open_pipe()
        except OSError as pipe_err:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", _IPC_TCP_PORT, limit=1024 * 1024 * 16)
            except OSError:
                raise ConnectionError(
                    f"Mnemostroma daemon not running (pipe and TCP failed): {pipe_err}\n"
                    "Start with: mnemostroma start"
                ) from pipe_err
    else:
        if not _SOCKET_PATH.exists():
            raise ConnectionError("Mnemostroma daemon not running.")
        try:
            reader, writer = await asyncio.open_unix_connection(str(_SOCKET_PATH), limit=1024 * 1024 * 16)
        except OSError as sock_err:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", _IPC_TCP_PORT, limit=1024 * 1024 * 16)
            except OSError:
                raise ConnectionError(f"Mnemostroma daemon not running: {sock_err}") from sock_err

    try:
        msg_id: int = _next_id()
        request: dict[str, Any] = {"id": msg_id, "tool": tool, "args": args}
        if isinstance(writer.get_extra_info("peername"), tuple):
            request["auth"] = TOKEN  # TCP fallback: the port is open to every local user
        payload: str = json.dumps(request, ensure_ascii=False)
        writer.write((payload + "\n").encode())
        await writer.drain()

        # Read with an explicit timeout to prevent thread starvation
        line: bytes = await asyncio.wait_for(reader.readline(), timeout=timeout)
        response: dict[str, Any] = json.loads(line.decode())

        if "error" in response:
            raise IPCToolError(response["error"], response.get("code"))
        return response.get("result")
    except TimeoutError as te:
        raise TimeoutError(f"Mnemostroma daemon IPC call timed out after {timeout} seconds") from te
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except (OSError, RuntimeError) as e:
            logger.debug("error closing IPC writer: %s", e)
