"""
MCP OAuth Adapter — единый сервер для всех чатов.
Порт: 8769

Архитектура:
- Каждый маршрут имеет изолированную auth-стратегию (AuthSelector)
- StreamableHTTPSessionManager живёт в lifespan, доступен через app.state
- SSE /messages проксируются на mcpsseadapter :8765
- OAuth-запросы (register, authorize, token) обрабатываются локально
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import functools
import hashlib
import hmac
import html
import inspect
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

import httpx
import uvicorn
from mnemostroma.core.log_filters import quiet_uvicorn_shutdown, redact_query_secrets
from mnemostroma.integration.body_limit import MIB, BodyLimitMiddleware
from mcp.server import NotificationOptions, Server as MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server import Server
from mcp.types import TextContent, Tool
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from mnemostroma.integration.tunnel.token import get_or_create_tunnel_token

from .common import (
    is_local_owner_request,
    safe_ipc_call,
    tool_failure,
    tool_result_text,
)
from .mcp_stdio_adapter import _TOOLS

logger: logging.Logger = logging.getLogger("mnemostroma.integration.mcp_oauth_adapter")

# ── In-memory OAuth state ─────────────────────────────────────────────────────
_clients: dict[str, dict[str, Any]] = {}
_codes:   dict[str, dict[str, Any]] = {}
_tokens:  dict[str, dict[str, Any]] = {}
# Authorization requests waiting for the owner: request_id -> validated parameters.
_pending: dict[str, dict[str, Any]] = {}
PENDING_REQUEST_TTL_SEC: int = 300
PENDING_REQUEST_LIMIT: int = 100
PENDING_PER_CLIENT_LIMIT: int = 3


class _RateLimit:
    """At most `limit` events per `window` seconds, process-wide."""

    def __init__(self, limit: int, window: float = 60.0) -> None:
        self.limit, self.window = limit, window
        self.events: list[float] = []

    def exhausted(self) -> bool:
        now = time.monotonic()
        self.events = [t for t in self.events if now - t < self.window]
        return len(self.events) >= self.limit

    def allow(self) -> bool:
        if self.exhausted():
            return False
        self.events.append(time.monotonic())
        return True


_register_limit = _RateLimit(20)
_secret_failures = _RateLimit(10)

# PATCH (C8, C11): TTL caps lowered per OAuth 2.1 hardening guidance.
ACCESS_TOKEN_TTL_SEC: int = 1800          # was 3600
AUTHORIZATION_CODE_TTL_SEC: int = 60      # was 300

MCP_SSE_UPSTREAM: str = "http://localhost:8765"

_MNEMO_DIR = Path.home() / ".mnemostroma"
_SSE_TOKEN_PATH = _MNEMO_DIR / "sse_token"
PUBLIC_URL: str = ""
OAUTH_METADATA: dict[str, Any] = {}
PROTECTED_RESOURCE_METADATA: dict[str, Any] = {}
CM_UPSTREAM: str = "http://localhost:3847"
TOKEN: str = ""


def _validate_oauth_token(token: str) -> bool:
    return bool(token and token in _tokens and time.time() < _tokens[token]["expires"])


# ── Route config (Sprint+1) ──────────────────────────────────────────────────

DEFAULT_ROUTES: dict[str, dict] = {
    "/mcp":                    {"auth": ["oauth"],             "client": "perplexity",  "transport": "streamable-http"},
    "/sse":                    {"auth": ["oauth", "bearer"],  "client": "claude",       "transport": "sse"},
    "/messages/":              {"auth": ["oauth", "bearer"],  "client": "claude",       "transport": "sse-messages"},
    "/mcp/chatgpt":            {"auth": ["oauth"],            "client": "chatgpt",      "transport": "streamable-http"},
    "/mcp/grok":               {"auth": ["bearer"],           "client": "grok",         "transport": "streamable-http"},
    "/context-manager":        {"auth": ["bearer"],           "client": "internal",     "transport": "proxy"},
    "/context-manager/{rest:path}": {"auth": ["bearer"],      "client": "internal",     "transport": "proxy"},
}

VALID_AUTH_MODES: set[str] = {"none", "bearer", "oauth", "api_key"}


@dataclass
class WatcherConfig:
    interval: float = 2.0
    backend: str = "auto"


@dataclass
class FullRouteConfig:
    routes: dict
    watcher: WatcherConfig


def _validate_route_config(data: dict) -> None:
    for path, cfg in data.get("routes", {}).items():
        auth = cfg.get("auth")
        if not isinstance(auth, list):
            raise ValueError(f"routes[{path}].auth must be a list, got {type(auth).__name__}")
        unknown = set(auth) - VALID_AUTH_MODES
        if unknown:
            raise ValueError(f"routes[{path}].auth contains unknown modes: {unknown}")
    watcher = data.get("watcher")
    if watcher is not None:
        if not isinstance(watcher, dict):
            raise ValueError(f"watcher must be a dict, got {type(watcher).__name__}")
        interval = watcher.get("interval", 2.0)
        if not isinstance(interval, (int, float)) or interval <= 0:
            raise ValueError(f"watcher.interval must be a positive number, got {interval!r}")
        backend = watcher.get("backend", "auto")
        if backend not in ("auto", "polling", "inotify"):
            raise ValueError(f"watcher.backend must be auto|polling|inotify, got {backend!r}")


def load_route_config(path: Path | None = None) -> FullRouteConfig:
    routes_path = path or (_MNEMO_DIR / "routes.json")
    if not routes_path.exists():
        return FullRouteConfig(routes=dict(DEFAULT_ROUTES), watcher=WatcherConfig())
    data = json.loads(routes_path.read_text(encoding="utf-8"))
    _validate_route_config(data)
    wc = data.get("watcher", {})
    watcher = WatcherConfig(
        interval=wc.get("interval", 2.0),
        backend=wc.get("backend", "auto"),
    )
    merged = {**DEFAULT_ROUTES, **data.get("routes", {})}
    return FullRouteConfig(routes=merged, watcher=watcher)


def local_only(handler: Callable) -> Callable:
    """Endpoints that expose secrets or control the tunnel: never through the tunnel."""

    @functools.wraps(handler)
    async def guarded(request: Request) -> Response:
        if not is_local_owner_request(request.headers):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return await handler(request)

    return guarded


def _build_routes(route_cfg: dict) -> list[Route]:
    routes = [
        Route("/.well-known/oauth-authorization-server", oauth_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]),
        Route("/mcp/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", protected_resource_metadata, methods=["GET"]),
        Route("/register", register, methods=["POST"]),
        Route("/authorize", authorize, methods=["GET"]),
        Route("/authorize/confirm", authorize_confirm, methods=["GET", "POST"]),
        Route("/token", token, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
        Route("/mcp-config", local_only(handle_mcp_config), methods=["GET"]),
    ]
    for path, cfg in route_cfg.items():
        modes = [AuthMode(m) for m in cfg["auth"]]
        transport = cfg.get("transport", "streamable-http")
        if transport == "streamable-http":
            routes.append(Route(path, endpoint=ASGIAppWrapper(AuthSelector(modes).require_asgi(handle_mcp)), methods=["GET", "POST", "DELETE"]))
        elif transport == "sse":
            routes.append(Route(path, endpoint=AuthSelector(modes).require_starlette(proxy_sse), methods=["GET"]))
        elif transport == "sse-messages":
            routes.append(Route(path, endpoint=AuthSelector(modes).require_starlette(proxy_messages), methods=["POST"]))
        elif transport == "proxy":
            routes.append(Route(path, endpoint=AuthSelector(modes).require_starlette(proxy_to_cm), methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"]))
        elif transport == "proxy-mcp":
            upstream = cfg.get("upstream", "http://localhost:8762")
            handler = _make_proxy_mcp_handler(upstream)
            routes.append(Route(path, endpoint=ASGIAppWrapper(AuthSelector(modes).require_asgi(handler)), methods=["GET", "POST", "DELETE"]))
    return routes


# ── RouteRegistry (Sprint+2) ──────────────────────────────────────────────────

@dataclass
class RouteEntry:
    auth_modes: list[AuthMode]
    handler: Callable
    methods: list[str]


class RouteRegistry:
    """Thread-safe реестр маршрутов. Copy-on-write для lock-free reads."""

    def __init__(self):
        self._routes: dict[str, RouteEntry] = {}
        self._lock = threading.RLock()

    def update(self, routes: dict[str, RouteEntry]) -> None:
        with self._lock:
            self._routes = dict(routes)

    def match(self, path: str) -> RouteEntry | None:
        with self._lock:
            snapshot = self._routes
        if path in snapshot:
            return snapshot[path]
        for pattern, entry in snapshot.items():
            if "{" in pattern:
                prefix = pattern.split("{")[0].rstrip("/")
                if path == prefix or path.startswith(prefix + "/"):
                    return entry
        return None

    @property
    def current(self) -> dict[str, RouteEntry]:
        with self._lock:
            return dict(self._routes)


# ── AuthMode & AuthSelector (per-route auth isolation) ────────────────────────

class AuthMode(Enum):
    NONE    = "none"     # Perplexity — no auth
    BEARER  = "bearer"   # Grok, прямые вызовы
    OAUTH   = "oauth"    # Claude, ChatGPT
    API_KEY = "api_key"  # optional ?api_key=TOKEN: open if absent, validated if present


class AuthSelector:
    """Per-route auth guard. Проверяет auth по списку разрешённых режимов.

    NOTE (C6 / Патч 5, вариант B): query-string токены (?token=, ?api_key=)
    остаются доступны ИСКЛЮЧИТЕЛЬНО для AuthMode.BEARER/API_KEY — это
    сознательный компромисс для клиентов вроде Grok без удобного способа
    задать заголовок. AuthMode.OAUTH принимает токен ТОЛЬКО из scope["oauth_token"],
    который заполняется OAuthTokenMiddleware исключительно из заголовка
    Authorization — никакого query-string пути для OAuth-токенов нет и не было.
    """

    def __init__(self, modes: list[AuthMode]):
        self.modes = modes

    def check(self, request: Request, scope: dict) -> bool:
        for mode in self.modes:
            if mode == AuthMode.NONE:
                return True
            if mode == AuthMode.BEARER:
                bearer = request.headers.get("Authorization", "")
                if bearer[:7].lower() == "bearer ":
                    bearer = "Bearer " + bearer[7:]
                api_key_header = request.headers.get("api-key", "")
                query_token = request.query_params.get("token", "")
                api_key_param = request.query_params.get("api_key", "")
                valid_token = get_or_create_tunnel_token()
                if (
                    bearer == f"Bearer {valid_token}"
                    or api_key_header == valid_token
                    or query_token == valid_token
                    or api_key_param == valid_token
                ):
                    return True
            if mode == AuthMode.API_KEY:
                api_key_param = request.query_params.get("api_key", "")
                api_key_header = request.headers.get("api-key", "")
                supplied = api_key_param or api_key_header
                # SPEC perplexity_connector_settings v1.0, Fix 1: absent key → CLOSED
                # (раньше absent → True «open access» — фейковая безопасность)
                if supplied and supplied == get_or_create_tunnel_token():
                    return True  # valid key → allow
                # absent or invalid key → fall through to next mode (→ 401)
            if mode == AuthMode.OAUTH:
                token = scope.get("oauth_token", "")
                if _validate_oauth_token(token):
                    return True
        return False

    def _check(self, request: Request) -> bool:
        """Convenience for unit tests. Injects request.state.oauth_token into scope."""
        oauth_token = getattr(request.state, "oauth_token", None) or ""
        scope = getattr(request, "scope", {})
        return self.check(request, {**scope, "oauth_token": oauth_token})

    def __call__(self, handler: Callable) -> Callable:
        """Универсальный ASGI wrapper: определяет тип handler и применяет auth."""
        sig = inspect.signature(handler)
        params = list(sig.parameters.keys())

        async def wrapper(scope, receive, send):
            request = Request(scope, receive)
            if not self.check(request, scope):
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
            if len(params) == 3:
                await handler(scope, receive, send)
            else:
                response = await handler(request)
                await response(scope, receive, send)
        return wrapper

    def require_asgi(self, handler):
        """Wrap ASGI handler (scope, receive, send) → проверяет auth перед вызовом."""
        async def wrapper(scope, receive, send):
            request = Request(scope, receive)
            if not self.check(request, scope):
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
            await handler(scope, receive, send)
        return wrapper

    def require_starlette(self, handler):
        """Wrap Starlette handler (request → response) → проверяет auth перед вызовом."""
        async def wrapper(request: Request) -> Response:
            if not self.check(request, request.scope):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await handler(request)
        return wrapper


# ── OAuth Token Middleware (ASGI-level, не ломает SSE streaming) ──────────────

class OAuthTokenMiddleware:
    """Извлекает Bearer token в scope['oauth_token'] для AuthSelector.

    По конструкции читает ТОЛЬКО заголовок Authorization — это единственный
    источник oauth_token в системе (C6 для OAuth-путей соблюдён на уровне
    архитектуры, не только валидации).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            auth = headers.get(b"authorization", b"").decode()
            if auth[:7].lower() == "bearer ":
                scope["oauth_token"] = auth[7:]
        await self.app(scope, receive, send)


# ── MCP Server factory ────────────────────────────────────────────────────────

# Keeps strong references to fire-and-forget tasks so GC doesn't kill them.
_bg_tasks: set[asyncio.Task] = set()


class _NotifyingServer(MCPServer):
    """Advertises tools.listChanged=true and sends list_changed after GET stream is ready."""

    def create_initialization_options(self, notification_options=None, experimental_capabilities=None):
        return super().create_initialization_options(
            notification_options=NotificationOptions(tools_changed=True),
            experimental_capabilities=experimental_capabilities,
        )

    # SDK silently drops a server-initiated notification if the client's GET/SSE
    # stream isn't registered yet (no exception, just a debug log) — there is no
    # readiness callback to await. Sending at two staggered delays instead of one
    # guess covers slow/fast clients; a duplicate list_changed is harmless (the
    # client just re-fetches tools/list).
    _LIST_CHANGED_DELAYS = (0.3, 1.2)

    async def _handle_message(self, message, session, lifespan_context, raise_exceptions=False):
        from mcp.types import ClientNotification, InitializedNotification
        await super()._handle_message(message, session, lifespan_context, raise_exceptions)
        if isinstance(message, ClientNotification) and isinstance(message.root, InitializedNotification):
            task = asyncio.create_task(self._send_list_changed_staggered(session))
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)

    @classmethod
    async def _send_list_changed_staggered(cls, session):
        elapsed = 0.0
        for delay in cls._LIST_CHANGED_DELAYS:
            await asyncio.sleep(delay - elapsed)
            elapsed = delay
            try:
                await session.send_tool_list_changed()
                logger.debug("Sent notifications/tools/list_changed (t=+%.1fs)", delay)
            except Exception as exc:
                logger.warning("send_tool_list_changed failed (t=+%.1fs): %s", delay, exc)


def _make_mcp_server() -> MCPServer:
    srv = _NotifyingServer("mnemostroma")

    @srv.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name=t["name"],
                description=t["description"],
                inputSchema=t["inputSchema"],
            )
            for t in _TOOLS
        ]

    @srv.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[TextContent]:
        try:
            result = await safe_ipc_call(name, arguments)
        except Exception as exc:
            logger.error("call_tool %r failed: %s", name, exc)
            raise tool_failure(exc) from None
        return [TextContent(type="text", text=tool_result_text(result))]

    return srv


# ── Helpers ───────────────────────────────────────────────────────────────────

def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _pkce_verify(verifier: str, challenge: str) -> bool:
    """PATCH (C12): constant-time comparison via hmac.compare_digest.

    Previously used plain `==` string equality, which leaks timing
    information proportional to the number of matching leading bytes,
    theoretically allowing an attacker to brute-force the challenge byte
    by byte. hmac.compare_digest runs in constant time regardless of
    where the strings first differ.
    """
    if not verifier or not challenge:
        return False
    digest: str = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


# ── ASGI wrapper for MCP handlers ─────────────────────────────────────────────

class ASGIAppWrapper:
    """Wraps an ASGI handler (scope, receive, send) → Starlette Route endpoint."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


# ── MCP handler — читает SM из app.state ─────────────────────────────────────

async def handle_mcp(scope, receive, send):
    # Intercept GET /mcp when Accept is NOT text/event-stream →
    # return tool list directly as JSON for Perplexity dashboard
    if scope.get("method") == "GET":
        raw_headers = dict(scope.get("headers", []))
        raw_accept = raw_headers.get(b"accept", b"*/*").decode()
        if b"text/event-stream" not in raw_accept.encode():
            response = JSONResponse(
                {"list": [
                    {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
                    for t in _TOOLS
                ]}
            )
            await response(scope, receive, send)
            return

    # Accept-patch для Perplexity (HTTP 406 workaround)
    # MCP Streamable HTTP spec требует: Accept: application/json, text/event-stream
    headers = list(scope.get("headers", []))
    accept_value = b"application/json, text/event-stream"
    has_accept = False
    for i, (k, v) in enumerate(headers):
        if k.lower() == b"accept":
            has_accept = True
            if b"application/json" not in v or b"text/event-stream" not in v:
                headers[i] = (b"accept", accept_value)
            break
    if not has_accept:
        headers.append((b"accept", accept_value))
    scope["headers"] = headers

    sm = scope["app"].state.sm if hasattr(scope["app"].state, "sm") else None
    if sm is not None and sm._task_group is not None:
        await sm.handle_request(scope, receive, send)
        return
    # Fallback: SM не стартовал — создаём временный со stateless
    sm = StreamableHTTPSessionManager(
        app=_make_mcp_server(),
        event_store=None,
        json_response=True,
        stateless=True,
    )
    async with sm.run():
        await sm.handle_request(scope, receive, send)


# ── RFC 8414 — OAuth Server Metadata ─────────────────────────────────────────

async def oauth_metadata(request: Request) -> JSONResponse:
    if OAUTH_METADATA:
        return JSONResponse(OAUTH_METADATA)
    base: str = _base_url(request)
    return JSONResponse({
        "issuer": base,
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        "registration_endpoint": f"{base}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
    })


async def protected_resource_metadata(request: Request) -> JSONResponse:
    if PROTECTED_RESOURCE_METADATA:
        return JSONResponse(PROTECTED_RESOURCE_METADATA)
    base: str = _base_url(request)
    return JSONResponse({
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        # PATCH note (C6): this applies to the OAuth-protected /mcp resource
        # specifically. Non-OAuth AuthMode.BEARER/API_KEY routes (e.g. /mcp/grok)
        # are a separate, explicitly documented auth mechanism and are NOT
        # covered by this RFC 9728 metadata document.
        "bearer_methods_supported": ["header"],
    })


# ── DCR — Dynamic Client Registration ───────────────────────────────────────

async def register(request: Request) -> JSONResponse:
    try:
        data: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    redirect_uris = data.get("redirect_uris")
    if not _valid_redirect_uris(redirect_uris):
        return JSONResponse(
            {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be a list of absolute URIs"},
            status_code=400,
        )
    if not _register_limit.allow():
        return JSONResponse({"error": "too_many_requests"}, status_code=429)

    auth_method = "none" if data.get("token_endpoint_auth_method") == "none" else "client_secret_post"
    client_id: str = secrets.token_urlsafe(16)
    reply: dict[str, Any] = {
        "client_id": client_id,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": auth_method,
    }
    _clients[client_id] = {"redirect_uris": list(redirect_uris)}
    if auth_method == "client_secret_post":  # public clients rely on PKCE alone
        _clients[client_id]["client_secret"] = reply["client_secret"] = secrets.token_urlsafe(32)
    return JSONResponse(reply, status_code=201)


def _valid_redirect_uris(value: Any) -> bool:
    """A non-empty list of absolute URIs; schemes that run code in the browser are refused."""
    if not isinstance(value, list) or not 0 < len(value) <= 10:
        return False
    for uri in value:
        if not isinstance(uri, str) or len(uri) > 2000 or any(c <= " " for c in uri):
            return False
        scheme = urlsplit(uri).scheme.lower()
        if not scheme or scheme in {"javascript", "data", "vbscript", "file"}:
            return False
    return True


# ── /authorize — PKCE S256 ──────────────────────────────────────────────────

async def authorize(request: Request) -> Response:
    p: dict[str, str] = dict(request.query_params)
    required: set[str] = {"client_id", "redirect_uri", "code_challenge", "response_type"}
    if not required.issubset(p):
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    # PATCH (C3): response_type must be exactly "code" — implicit grant killed.
    if p["response_type"] != "code":
        return JSONResponse({"error": "unsupported_response_type"}, status_code=400)

    if p.get("code_challenge_method", "S256") != "S256":
        return JSONResponse({"error": "invalid_request", "error_description": "Only S256 supported"}, status_code=400)

    # PATCH (C5, CRITICAL): redirect_uri MUST exactly match a URI registered
    # for this client_id. Previously this was taken verbatim from the request
    # with no validation — an attacker could redirect the authorization code
    # to an arbitrary domain (open redirect / code theft).
    client_id = p["client_id"]
    registered_client = _clients.get(client_id)
    if registered_client is None:
        return JSONResponse({"error": "invalid_client"}, status_code=400)
    if p["redirect_uri"] not in registered_client.get("redirect_uris", []):
        return JSONResponse(
            {
                "error": "invalid_request",
                "error_description": "redirect_uri not registered for this client",
            },
            status_code=400,
        )

    now = time.time()
    for rid in [r for r, e in _pending.items() if e["expires"] < now]:
        del _pending[rid]
    own = [r for r, e in _pending.items() if e["client_id"] == client_id]
    for rid in own[: max(0, len(own) - PENDING_PER_CLIENT_LIMIT + 1)]:
        del _pending[rid]
    while len(_pending) >= PENDING_REQUEST_LIMIT:
        del _pending[next(iter(_pending))]

    request_id = secrets.token_urlsafe(32)
    _pending[request_id] = {
        "client_id": client_id,
        "pkce_challenge": p["code_challenge"],
        "redirect_uri": p["redirect_uri"],
        "state": p.get("state", ""),
        "expires": now + PENDING_REQUEST_TTL_SEC,
    }
    get_consent_secret()  # create the file before the owner is asked for it
    return _consent_page(request_id, p["redirect_uri"])


def get_consent_secret() -> str:
    """The owner's approval secret. Never sent anywhere; read it from the file."""
    path = _MNEMO_DIR / "oauth_consent_secret"
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        value = ""
    if value:
        return value
    value = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    return value


def _consent_page(request_id: str, redirect_uri: str, error: str = "") -> Response:
    page = (
        "<html><body><h2>Allow access to your Mnemostroma memory?</h2>"
        f"<p>The client will be redirected to <code>{html.escape(redirect_uri)}</code></p>"
        f"<p>{html.escape(error)}</p>"
        '<form method="post" action="authorize/confirm">'
        f'<input type="hidden" name="request_id" value="{request_id}">'
        "<p>Secret from <code>~/.mnemostroma/oauth_consent_secret</code>:</p>"
        '<input type="password" name="secret" required autofocus>'
        '<button type="submit">Allow</button></form>'
        "<p>If you did not start this connection, close this tab.</p></body></html>"
    )
    return Response(
        page,
        status_code=401 if error else 200,
        media_type="text/html",
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
    )


async def authorize_confirm(request: Request) -> Response:
    """The only place where an authorization code is created: after the owner's secret."""
    form: Any = await request.form() if request.method == "POST" else {}
    request_id = str(form.get("request_id", ""))
    entry = _pending.get(request_id)
    if not entry or time.time() > entry["expires"]:
        page = "<html><body><h2>Invalid or expired authorization request.</h2></body></html>"
        return Response(page, status_code=400, media_type="text/html")

    if _secret_failures.exhausted():
        return JSONResponse({"error": "too_many_requests"}, status_code=429)
    supplied = str(form.get("secret", "")).strip()
    if not hmac.compare_digest(supplied.encode(), get_consent_secret().encode()):
        logger.warning("OAuth approval refused: wrong secret (client %s)", entry["client_id"])
        _secret_failures.allow()
        return _consent_page(request_id, entry["redirect_uri"], "Wrong secret.")

    del _pending[request_id]
    code: str = secrets.token_urlsafe(32)
    _codes[code] = {
        "client_id": entry["client_id"],
        "pkce_challenge": entry["pkce_challenge"],
        "redirect_uri": entry["redirect_uri"],
        "expires": time.time() + AUTHORIZATION_CODE_TTL_SEC,  # PATCH (C11): 60s
    }
    query = {"code": code}
    if entry["state"]:
        query["state"] = entry["state"]
    separator = "&" if "?" in entry["redirect_uri"] else "?"
    return RedirectResponse(
        f"{entry['redirect_uri']}{separator}{urlencode(query)}", status_code=302
    )


# ── /token — code → access_token ─────────────────────────────────────────────

async def token(request: Request) -> JSONResponse:
    form: Any = await request.form()

    # PATCH (C4): explicit grant_type check. Only authorization_code is
    # supported by this adapter today; anything else (including the
    # abolished "password" grant) is rejected with the correct OAuth error.
    grant_type: str = form.get("grant_type", "authorization_code")
    if grant_type != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    code: str | None = form.get("code")
    verifier: str | None = form.get("code_verifier")
    redirect_uri: str | None = form.get("redirect_uri")
    if not code:
        return JSONResponse({"error": "invalid_request", "error_description": "Missing code"}, status_code=400)

    entry: dict[str, Any] | None = _codes.pop(str(code), None)
    if not entry or time.time() > entry["expires"]:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)

    # PATCH (C5 re-check at token time): if the client supplies redirect_uri
    # here (RFC 6749 §4.1.3 requires it when it was present at /authorize),
    # it must match what was bound to this code.
    if redirect_uri is not None and redirect_uri != entry["redirect_uri"]:
        return JSONResponse(
            {"error": "invalid_grant", "error_description": "redirect_uri mismatch"},
            status_code=400,
        )

    if not verifier or not _pkce_verify(str(verifier), entry["pkce_challenge"]):
        return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)

    # PATCH (P0-3, CRITICAL): verify client_secret for confidential clients.
    # Previously the adapter advertised "client_secret_post" as a supported
    # auth method in its metadata but never actually read or checked
    # client_secret here — anyone holding a valid (code, verifier) pair
    # succeeded regardless of whether they knew the client's secret.
    registered_client = _clients.get(entry["client_id"])
    client_secret_supplied = form.get("client_secret")
    expected_secret = registered_client.get("client_secret") if registered_client else None
    if expected_secret:
        supplied = str(client_secret_supplied or "")
        if not hmac.compare_digest(supplied, expected_secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401)

    access_token: str = secrets.token_urlsafe(32)
    _tokens[access_token] = {
        "client_id": entry["client_id"],
        "expires": time.time() + ACCESS_TOKEN_TTL_SEC,  # PATCH (C8): 1800s, was 3600s
    }
    response = JSONResponse({
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_TTL_SEC,
    })
    response.headers["Cache-Control"] = "no-store"  # PATCH (C13)
    return response


# ── proxy-mcp: generic HTTP pass-through to upstream MCP server ──────────────

def _make_proxy_mcp_handler(upstream: str):
    """Returns ASGI handler that proxies Streamable HTTP MCP requests to upstream."""
    _STRIP_REQ  = {"host", "content-length", "transfer-encoding"}
    _STRIP_RESP = {"content-length", "content-encoding", "transfer-encoding",
                   "connection", "keep-alive", "server", "date"}

    async def handle(scope, receive, send):
        request = Request(scope, receive)
        method  = request.method
        body    = await request.body() if method in ("POST", "PUT", "PATCH") else None
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _STRIP_REQ}
        url     = upstream.rstrip("/") + "/mcp"

        async with httpx.AsyncClient(timeout=60) as client:
            upstream_resp = await client.request(
                method, url, content=body, headers=headers,
            )

        resp_headers = {k: v for k, v in upstream_resp.headers.items()
                        if k.lower() not in _STRIP_RESP}
        response = Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )
        await response(scope, receive, send)

    return handle


# ── SSE proxy → mcpsseadapter :8765 ──────────────────────────────────────────

def _clean_response_headers(upstream_headers: dict[str, str]) -> dict[str, str]:
    exclude = {
        "content-length", "content-encoding", "transfer-encoding",
        "connection", "keep-alive", "proxy-authenticate",
        "proxy-authorization", "te", "trailer", "upgrade", "server", "date",
    }
    return {k: v for k, v in upstream_headers.items() if k.lower() not in exclude}


async def proxy_sse(request: Request) -> Response:
    logger.info("Incoming /sse request")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "authorization")}
    internal_token = _get_internal_token()
    if internal_token:
        headers["Authorization"] = f"Bearer {internal_token}"

    async def stream_generator() -> AsyncGenerator[bytes, None]:
        try:
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream("GET", f"{MCP_SSE_UPSTREAM}/sse",
                                         headers=headers,
                                         timeout=None) as upstream:
                    async for chunk in upstream.aiter_bytes():
                        yield chunk
        except Exception as e:
            logger.error("Error in /sse proxy stream: %s", e)

    return StreamingResponse(
        stream_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def proxy_messages(request: Request) -> Response:
    logger.info("Incoming /messages request")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in ("host", "authorization", "content-length")}
    internal_token = _get_internal_token()
    if internal_token:
        headers["Authorization"] = f"Bearer {internal_token}"
    target = f"{MCP_SSE_UPSTREAM}/messages/"
    if request.url.query:
        target += f"?{request.url.query}"
    try:
        async with httpx.AsyncClient() as client:
            upstream = await client.request(
                method=request.method, url=target, headers=headers,
                content=await request.body(), timeout=30,
            )
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=_clean_response_headers(dict(upstream.headers)),
        )
    except Exception as e:
        logger.error("Failed to proxy /messages request: %s", e)
        return JSONResponse({"error": "bad_gateway", "message": str(e)}, status_code=502)


def _get_internal_token() -> str:
    return _SSE_TOKEN_PATH.read_text(encoding="utf-8").strip() if _SSE_TOKEN_PATH.exists() else ""


# ── /health — включает mcpConfirmed для тестов SPEC ──────────────────────────

async def health(request: Request) -> JSONResponse:
    app = request.scope.get("app", {})
    registry = getattr(app.state, "registry", None) if hasattr(app.state, "registry") else None
    metrics = getattr(app.state, "metrics", None) if hasattr(app.state, "metrics") else None

    if registry is not None:
        routes_map = registry.current
        active_count = len(routes_map)
        paths = sorted(routes_map.keys())
    else:
        active_count = 0
        paths = []

    reload_info = metrics.snapshot() if metrics else {
        "total_attempts": 0,
        "total_successes": 0,
        "total_errors": 0,
        "last_reload_time": None,
        "last_error_time": None,
        "last_error_message": None,
    }

    return JSONResponse({
        "status": "ok",
        "mcpConfirmed": True,
        "daemon": "ok",
        "routes": {
            "active_count": active_count,
            "paths": paths,
        },
        "reload": reload_info,
    })


# ── /mcp-config — полный конфиг (Sprint+1) ────────────────────────────────────

def _read_serveo_url() -> str | None:
    p = _MNEMO_DIR / "serveo_url"
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def _read_tunnel_token() -> str | None:
    p = _MNEMO_DIR / "tunnel_token"
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


async def _probe_daemon_status() -> str:
    try:
        await safe_ipc_call("health")
        return "ok"
    except Exception:
        return "unreachable"


async def handle_mcp_config(request: Request) -> JSONResponse:
    serveo_url = _read_serveo_url()
    tunnel_token = _read_tunnel_token()
    route_cfg = getattr(request.scope.get("app", {}).state, "route_config", None) or load_route_config()
    routes = route_cfg.routes if isinstance(route_cfg, FullRouteConfig) else route_cfg
    routes_out = {}
    for path, cfg in routes.items():
        auth_modes = cfg.get("auth", [])
        base_url = f"{serveo_url}{path}" if serveo_url else None

        has_oauth = "oauth" in auth_modes
        has_bearer = "bearer" in auth_modes

        if has_bearer and not has_oauth and tunnel_token and base_url:
            full_url = f"{base_url}?api_key={tunnel_token}"
        else:
            full_url = base_url

        routes_out[path] = {
            "url": base_url,
            "fullurl": full_url,
            "auth": auth_modes,
            "client": cfg.get("client"),
            "transport": cfg.get("transport"),
            "bearer_token": tunnel_token if has_bearer else None,
            "needs_token": has_bearer and not has_oauth,
        }
    return JSONResponse({
        "serveo_url": serveo_url,
        "tunnel_token": tunnel_token,
        "routes": routes_out,
        "daemon_status": await _probe_daemon_status(),
    })


# ── Context-manager proxy → :3847 (BEARER required) ──────────────────────────

async def proxy_to_cm(request: Request) -> Response:
    path = request.url.path.removeprefix("/context-manager") or "/"
    if not path.startswith("/"):  # anything else would rewrite the upstream authority
        return JSONResponse({"error": "not_found"}, status_code=404)
    target = f"{CM_UPSTREAM}{path}"
    if request.url.query:
        target += f"?{request.url.query}"
    try:
        async with httpx.AsyncClient() as client:
            upstream = await client.request(
                method=request.method, url=target,
                headers={k: v for k, v in request.headers.items() if k.lower() not in ("host", "authorization")},
                content=await request.body(), timeout=30,
            )
        return Response(content=upstream.content, status_code=upstream.status_code, headers=dict(upstream.headers))
    except httpx.ConnectError:
        return JSONResponse({"error": "bad_gateway", "message": "context-manager unavailable"}, status_code=502)
    except httpx.TimeoutException:
        return JSONResponse({"error": "gateway_timeout", "message": "context-manager timeout"}, status_code=504)
    except Exception:
        logger.warning("context-manager proxy failed", exc_info=True)
        return JSONResponse({"error": "bad_gateway"}, status_code=502)


# ── Handler map & config-to-entries (Sprint+2) ────────────────────────────────

async def tunnel_status(request: Request) -> JSONResponse:
    url_file = Path.home() / ".mnemostroma" / "tunnel_url"
    pid_file = Path.home() / ".mnemostroma" / "serveo_tunnel.pid"

    url = None
    pid = None
    pid_alive = False

    if url_file.exists():
        try:
            url = url_file.read_text(encoding="utf-8").strip() or None
        except Exception:
            pass

    if pid_file.exists():
        try:
            import psutil
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            pid_alive = psutil.pid_exists(pid)
        except Exception:
            pass

    active = bool(url) and (not pid_file.exists() or pid_alive)

    return JSONResponse({
        "active": active,
        "url": url,
        "pid": pid
    })

async def tunnel_start(request: Request) -> JSONResponse:
    from mnemostroma.integration.tunnel.resolve import resolve_mnemostroma_executable
    cmd = resolve_mnemostroma_executable() + ["tunnel", "start"]
    try:
        await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        url_file = Path.home() / ".mnemostroma" / "tunnel_url"
        for _ in range(40):
            await asyncio.sleep(0.5)
            if url_file.exists() and url_file.read_text(encoding="utf-8").strip():
                url = url_file.read_text(encoding="utf-8").strip()
                return JSONResponse({"started": True, "url": url})
        return JSONResponse({"started": False, "error": "timeout"}, status_code=504)
    except FileNotFoundError as e:
        return JSONResponse({"started": False, "error": str(e)}, status_code=500)

async def tunnel_stop(request: Request) -> JSONResponse:
    from mnemostroma.integration.tunnel.resolve import resolve_mnemostroma_executable
    cmd = resolve_mnemostroma_executable() + ["tunnel", "stop"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    except Exception as e:
        return JSONResponse({"stopped": False, "error": str(e)}, status_code=500)
    return JSONResponse({"stopped": True})

_HANDLER_MAP: dict[str, Callable] = {
    "streamable-http": handle_mcp,
    "sse":             proxy_sse,
    "sse-messages":    proxy_messages,
    "proxy":           proxy_to_cm,
}

_METHODS_MAP: dict[str, list[str]] = {
    "streamable-http": ["GET", "POST", "DELETE"],
    "sse":             ["GET"],
    "sse-messages":    ["POST"],
    "proxy":           ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
}

_SERVICE_ENTRIES: dict[str, RouteEntry] = {
    "/.well-known/oauth-authorization-server":      RouteEntry([AuthMode.NONE], oauth_metadata, ["GET"]),
    "/.well-known/oauth-protected-resource":        RouteEntry([AuthMode.NONE], protected_resource_metadata, ["GET"]),
    "/mcp/.well-known/oauth-protected-resource":    RouteEntry([AuthMode.NONE], protected_resource_metadata, ["GET"]),
    "/.well-known/oauth-protected-resource/mcp":    RouteEntry([AuthMode.NONE], protected_resource_metadata, ["GET"]),
    "/register":          RouteEntry([AuthMode.NONE], register,          ["POST"]),
    "/authorize":         RouteEntry([AuthMode.NONE], authorize,         ["GET"]),
    "/authorize/confirm": RouteEntry([AuthMode.NONE], authorize_confirm, ["GET", "POST"]),
    "/token":             RouteEntry([AuthMode.NONE], token,             ["POST"]),
    "/health":            RouteEntry([AuthMode.NONE], health,            ["GET"]),
    "/mcp-config":        RouteEntry([AuthMode.NONE], local_only(handle_mcp_config), ["GET"]),
    "/tunnel/status":     RouteEntry([AuthMode.NONE], local_only(tunnel_status),     ["GET"]),
    "/tunnel/start":      RouteEntry([AuthMode.NONE], local_only(tunnel_start),      ["POST"]),
    "/tunnel/stop":       RouteEntry([AuthMode.NONE], local_only(tunnel_stop),       ["POST"]),
}


def _config_to_entries(routes: dict) -> dict[str, RouteEntry]:
    entries = {}
    for path, cfg in routes.items():
        transport = cfg.get("transport", "streamable-http")
        if transport == "proxy-mcp":
            upstream = cfg.get("upstream", "http://localhost:8762")
            handler  = _make_proxy_mcp_handler(upstream)
            methods  = ["GET", "POST", "DELETE"]
        else:
            handler = _HANDLER_MAP.get(transport)
            if handler is None:
                raise ValueError(f"Unknown transport: {transport!r}")
            methods = list(_METHODS_MAP[transport])
        entries[path] = RouteEntry(
            auth_modes=[AuthMode(m) for m in cfg["auth"]],
            handler=handler,
            methods=methods,
        )
    return entries


# ── Watch backends (Sprint+3) ──────────────────────────────────────────────

def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


class WatchBackend(Protocol):
    async def watch(self, path: Path, interval: float) -> AsyncIterator[float]: ...


class InotifyBackend:
    def __init__(self):
        try:
            import watchfiles as _wf
            self._watchfiles = _wf
        except ImportError:
            raise RuntimeError("watchfiles not installed")

    async def watch(self, path: Path, interval: float) -> AsyncIterator[float]:
        last_mtime = _mtime(path)
        while True:
            await asyncio.sleep(interval)
            mtime = _mtime(path)
            if mtime != last_mtime:
                last_mtime = mtime
                yield mtime


class PollingBackend:
    async def watch(self, path: Path, interval: float) -> AsyncIterator[float]:
        last_mtime = _mtime(path)
        while True:
            await asyncio.sleep(interval)
            mtime = _mtime(path)
            if mtime != last_mtime:
                last_mtime = mtime
                yield mtime


def _make_watch_backend_from_config(config: WatcherConfig) -> WatchBackend:
    if config.backend == "inotify":
        if sys.platform == "win32":
            logger.warning(
                "InotifyBackend недоступен на Windows — "
                "используется PollingBackend. "
                "Установите 'backend': 'polling' в routes.json."
            )
            return PollingBackend()
        return InotifyBackend()
    elif config.backend == "polling":
        return PollingBackend()
    else:  # "auto"
        if sys.platform == "win32":
            return PollingBackend()
        try:
            return InotifyBackend()
        except RuntimeError:
            return PollingBackend()


# ── ReloadMetrics (Sprint+3) ──────────────────────────────────────────────

@dataclass
class ReloadMetrics:
    total_attempts: int = 0
    total_successes: int = 0
    total_errors: int = 0
    last_reload_time: float | None = None
    last_error_time: float | None = None
    last_error_message: str | None = None

    def __post_init__(self):
        self._lock = threading.RLock()

    def record_success(self) -> None:
        with self._lock:
            self.total_attempts += 1
            self.total_successes += 1
            self.last_reload_time = time.time()

    def record_error(self, message: str) -> None:
        with self._lock:
            self.total_attempts += 1
            self.total_errors += 1
            self.last_error_time = time.time()
            self.last_error_message = message

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "total_attempts": self.total_attempts,
                "total_successes": self.total_successes,
                "total_errors": self.total_errors,
                "last_reload_time": self.last_reload_time,
                "last_error_time": self.last_error_time,
                "last_error_message": self.last_error_message,
            }


# ── DynamicRouter (Sprint+2) ─────────────────────────────────────────────────

class DynamicRouter:
    """Единственный catch-all Route. Диспатчит запросы через RouteRegistry."""

    def __init__(self, registry: RouteRegistry):
        self.registry = registry

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return

        path = scope.get("path", "/")
        method = scope.get("method", "GET").upper()

        entry = self.registry.match(path)
        if entry is None:
            await Response("Not Found", status_code=404)(scope, receive, send)
            return

        if method not in entry.methods:
            await Response("Method Not Allowed", status_code=405)(scope, receive, send)
            return

        handler = AuthSelector(entry.auth_modes)(entry.handler)
        await handler(scope, receive, send)


# ── RouteFileWatcher (Sprint+2) ──────────────────────────────────────────────

class RouteFileWatcher:
    """Следит за routes.json, обновляет registry при изменении."""

    def __init__(
        self,
        path: Path,
        registry: RouteRegistry,
        interval: float = 2.0,
        backend: WatchBackend | None = None,
        metrics: ReloadMetrics | None = None,
    ):
        self.path = path
        self.registry = registry
        self.interval = interval
        self.backend = backend or PollingBackend()
        self.metrics = metrics
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="route-watcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        async for _ in self.backend.watch(self.path, self.interval):
            try:
                await self._reload()
            except Exception as e:
                logger.warning("route-watcher error: %s", e)

    async def _reload(self) -> None:
        try:
            new_full = load_route_config(self.path)
            new_entries = _config_to_entries(new_full.routes)
            all_entries = dict(_SERVICE_ENTRIES)
            all_entries.update(new_entries)
            self.registry.update(all_entries)
            if self.metrics:
                self.metrics.record_success()
            logger.info("routes.json reloaded: %d routes", len(new_entries))
        except (ValueError, json.JSONDecodeError) as e:
            if self.metrics:
                self.metrics.record_error(str(e))
            logger.error("routes.json reload failed (keeping current): %s", e)


# ── App ───────────────────────────────────────────────────────────────────────

class DebugMiddleware:
    """Логирует каждый HTTP запрос/ответ при MNEMOSTROMA_DEBUG."""

    DEBUG = os.environ.get("MNEMOSTROMA_DEBUG", "0")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or self.DEBUG == "0":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        body = await request.body()

        logger.debug("─" * 60)
        safe_url = redact_query_secrets(str(request.url))
        logger.debug(">>> %s %s", request.method, safe_url)
        secret_headers = {"authorization", "api-key", "cookie"}
        logger.debug(">>> Headers: %s", {
            k: "***" if k.lower() in secret_headers else v for k, v in request.headers.items()
        })
        if body:
            logger.debug(">>> Body: %s", body.decode(errors="replace")[:2000])

        response_body = bytearray()
        is_streaming = False

        async def send_wrapper(message):
            nonlocal is_streaming
            if message["type"] == "http.response.start":
                logger.debug("<<< Status: %d", message.get("status", 0))
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if message.get("more_body"):
                    is_streaming = True
                    # SSE: log chunk inline and always forward immediately
                    if chunk:
                        logger.debug("<<< SSE: %s", chunk.decode(errors="replace")[:500])
                else:
                    response_body.extend(chunk)
                    if not is_streaming:
                        logger.debug("<<< Body: %s", bytes(response_body).decode(errors="replace")[:2000])
            await send(message)

        # Must pass the real receive so SSE/streaming can detect http.disconnect
        _consumed = False

        async def receive_wrapper():
            nonlocal _consumed
            if not _consumed:
                _consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, receive_wrapper, send_wrapper)


class ServeoHeaderASGIMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"serveo-skip-browser-warning", b"true"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


def make_app(
    routes_config_path: str | Path | None = None,
    watch_interval: float = 2.0,
) -> Starlette:
    routes_path = Path(routes_config_path) if routes_config_path else (_MNEMO_DIR / "routes.json")
    registry = RouteRegistry()

    full_config = load_route_config(routes_path)
    watcher_config = full_config.watcher
    if watch_interval != 2.0:
        watcher_config.interval = watch_interval
    backend = _make_watch_backend_from_config(watcher_config)
    metrics = ReloadMetrics()
    watcher = RouteFileWatcher(
        routes_path,
        registry,
        interval=watcher_config.interval,
        backend=backend,
        metrics=metrics,
    )

    router = DynamicRouter(registry)

    initial_routes = full_config.routes
    all_entries = dict(_SERVICE_ENTRIES)
    all_entries.update(_config_to_entries(initial_routes))
    registry.update(all_entries)

    @asynccontextmanager
    async def _lifespan(app: Starlette):
        sm = StreamableHTTPSessionManager(
            app=_make_mcp_server(),
            event_store=None,
            json_response=True,
            stateless=True,
        )
        app.state.sm = sm
        app.state.registry = registry
        app.state.metrics = metrics
        app.state.watcher = watcher
        app.state.route_config = full_config
        reloaded = dict(_SERVICE_ENTRIES)
        reloaded.update(_config_to_entries(full_config.routes))
        registry.update(reloaded)
        await watcher.start()
        async with sm.run():
            yield
        await watcher.stop()
        app.state.sm = None

    return Starlette(
        lifespan=_lifespan,
        routes=[Route("/{path:path}", endpoint=router)],
        middleware=[
            Middleware(BodyLimitMiddleware, max_bytes=8 * MIB),
            Middleware(DebugMiddleware),
            Middleware(OAuthTokenMiddleware),
            Middleware(CORSMiddleware,
                       allow_origins=["*"],
                       allow_methods=["*"],
                       allow_headers=["*"]),
            Middleware(ServeoHeaderASGIMiddleware),
        ],
    )


app: Starlette = make_app()


if __name__ == "__main__":
    parser: argparse.ArgumentParser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument("--public-url", type=str, required=True,
                        help="Public URL for OAuth endpoints (e.g., https://alice.serveo.net)")
    args: argparse.Namespace = parser.parse_args()
    PUBLIC_URL = args.public_url

    OAUTH_METADATA.update({
        "issuer": PUBLIC_URL,
        "authorization_endpoint": f"{PUBLIC_URL}/authorize",
        "token_endpoint": f"{PUBLIC_URL}/token",
        "registration_endpoint": f"{PUBLIC_URL}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
    })

    PROTECTED_RESOURCE_METADATA.update({
        "resource": f"{PUBLIC_URL}/mcp",
        "authorization_servers": [PUBLIC_URL],
        "bearer_methods_supported": ["header"],
    })

    debug = os.environ.get("MNEMOSTROMA_DEBUG", "0")
    log_level = "debug" if debug != "0" else "info"
    logging.basicConfig(level=getattr(logging, log_level.upper()))
    quiet_uvicorn_shutdown()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level=log_level)
