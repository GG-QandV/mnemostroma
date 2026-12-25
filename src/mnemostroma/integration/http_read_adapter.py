# SPDX-License-Identifier: FSL-1.1-MIT
"""
HTTP Read Adapter — lightweight REST endpoint for direct memory retrieval.

Provides POST /memory/<tool> routes that call safe_ipc_call() directly,
bypassing MCP protocol overhead. Intended for CLI/IDE integrations where
the client config specifies base_url + token instead of MCP transport.

Auth: same Bearer token as mcp_http_adapter (reads ~/.mnemostroma/sse_token).
Port: 8762 (configurable via config.http_read.port).

Read-only API except ctx/bridge (session handoff write). Agent never writes memory
otherwise — Observer handles that.
"""
import asyncio
import hmac
import json
import logging
import os

import uvicorn
from mnemostroma.core.log_filters import quiet_uvicorn_shutdown
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .body_limit import MIB, BodyLimitMiddleware
from .common import (
    LOCAL_CORS_ORIGIN_REGEX,
    TOKEN,
    IPCToolError,
    PrivateNetworkAccessMiddleware,
    safe_ipc_call,
)

logger = logging.getLogger("mnemostroma.http_read_adapter")

# ── Allowed read-only tools ───────────────────────────────────────────
# Note: ctx/bridge is the single write-capable route (session handoff);
# everything else is read-only. All other memory writes belong to Observer.
_READ_TOOLS: dict[str, str] = {
    "ctx/semantic":    "ctx_semantic",
    "ctx/anchors":     "ctx_anchors",
    "ctx/search":      "ctx_search",
    "ctx/recent":      "ctx_recent",
    "ctx/get":         "ctx_get",
    "ctx/bridge":      "ctx_bridge",
    "ctx/full":        "ctx_full",
    "content/search":  "content_search",
    "content/raw":     "content_raw",
}

# ── Auth ──────────────────────────────────────────────────────────────

def _check_auth(request: Request) -> bool:
    """Constant-time token check; fail-closed on empty server token.

    Empty TOKEN (e.g. corrupted/emptied token file) must reject ALL requests,
    otherwise '' == '' would authenticate header-less requests (auth bypass).
    """
    if not TOKEN:
        return False
    provided: str | None = None
    bearer = request.headers.get("Authorization", "")
    if bearer.startswith("Bearer "):
        provided = bearer[7:]
    if provided is None:
        api_key = request.headers.get("api-key")
        if api_key is not None:
            provided = api_key
    if provided is None:
        query = request.query_params.get("token")
        if query is not None:
            provided = query
    if provided is None:
        return False
    return hmac.compare_digest(provided, TOKEN)

# ── Route handlers ────────────────────────────────────────────────────

async def handle_tool(request: Request) -> JSONResponse:
    """Dispatch POST /memory/<tool> to safe_ipc_call."""
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    route_key = request.path_params.get("tool", "")
    tool_name = _READ_TOOLS.get(route_key)
    if not tool_name:
        return JSONResponse(
            {"error": f"unknown tool route: {route_key!r}", "available": list(_READ_TOOLS.keys())},
            status_code=404,
        )

    raw = await request.body()
    if raw:
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                return JSONResponse(
                    {"error": "request body must be a JSON object"},
                    status_code=400,
                )
        except Exception:
            return JSONResponse({"error": "malformed JSON body"}, status_code=400)
    else:
        body = {}

    try:
        result = await safe_ipc_call(tool_name, body)
        payload = result if isinstance(result, (dict, list)) else {"result": result}
        return JSONResponse(payload)
    except IPCToolError as exc:
        if exc.code in ("missing_arg", "invalid_args"):
            return JSONResponse({"error": str(exc)}, status_code=400)
        logger.error("handle_tool %r failed: %s", tool_name, exc)
        return JSONResponse({"error": "internal error"}, status_code=500)
    except Exception as exc:
        logger.error("handle_tool %r failed: %s", tool_name, exc, exc_info=True)
        return JSONResponse({"error": "internal error"}, status_code=500)


async def handle_health(request: Request) -> JSONResponse:
    try:
        await safe_ipc_call("ctx_active", {})
        return JSONResponse({"status": "ok", "adapter": "http_read", "daemon": "connected"})
    except Exception as exc:
        logger.error("health check failed: %s", exc, exc_info=True)
        return JSONResponse(
            {"status": "error", "daemon": "disconnected"}, status_code=503
        )


async def handle_routes(request: Request) -> JSONResponse:
    """List available tool routes — useful for IDE config autocomplete."""
    return JSONResponse({
        "routes": [f"/memory/{k}" for k in _READ_TOOLS],
        "auth": "Bearer token (same as MCP HTTP adapter)",
    })

# ── App factory ───────────────────────────────────────────────────────

def make_http_read_app() -> Starlette:
    return Starlette(
        debug=os.getenv("MNEMO_DEBUG", "false").lower() == "true",
        routes=[
            Route("/memory/{tool:path}", endpoint=handle_tool,   methods=["POST"]),
            Route("/health",             endpoint=handle_health,  methods=["GET"]),
            Route("/routes",             endpoint=handle_routes,  methods=["GET"]),
        ],
        middleware=[
            # Local-only API: a foreign Host means DNS rebinding.
            Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"]),
            Middleware(BodyLimitMiddleware, max_bytes=MIB),
            Middleware(PrivateNetworkAccessMiddleware),
            Middleware(CORSMiddleware, allow_origin_regex=LOCAL_CORS_ORIGIN_REGEX,
                       allow_methods=["*"], allow_headers=["*"]),
        ],
    )

# ── Runner ────────────────────────────────────────────────────────────

async def run(
    conductor=None,
    port: int = 8762,
    host: str = "127.0.0.1",
) -> None:
    embedded = conductor is not None
    quiet_uvicorn_shutdown()
    config = uvicorn.Config(
        make_http_read_app(),
        host=host,
        port=port,
        log_level="warning" if embedded else "info",
        timeout_keep_alive=120,
        timeout_graceful_shutdown=10,
    )
    server = uvicorn.Server(config)

    if not embedded:
        import logging as _log
        _log.basicConfig(level=_log.INFO)
        logger.info("Mnemostroma HTTP Read Adapter starting...")
        logger.info("  Read API: http://%s:%s/memory/<tool> (Auth required)", host, port)
        logger.info("  Routes:   http://%s:%s/routes", host, port)
        logger.info("  Health:   http://%s:%s/health", host, port)
    else:
        logger.info("Embedded HTTP Read server starting on %s:%s", host, port)

    await server.serve()


if __name__ == "__main__":
    asyncio.run(run())
