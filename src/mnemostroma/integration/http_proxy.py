# SPDX-License-Identifier: FSL-1.1-MIT
"""HTTP Reverse Proxy — transparent agent I/O interception.

BEFORE request → IPC "inject"      → <memory_context> in system prompt
AFTER response → IPC "outbox_put" → Observer writes to RAM/SQLite

Agent: ANTHROPIC_BASE_URL=http://127.0.0.1:8767

Reliability:
  • Circuit Breaker — fail-open if daemon is unavailable
  • SO_REUSEPORT   — fast restart without "port in use"
  • streaming finally — Observer receives text even on disconnect
  • Correlation ID  — stable session_id via X-Session-Id
"""
import asyncio
import hashlib
import json
import logging
import os
import socket
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from mnemostroma.circuit_breaker import CircuitBreaker
from mnemostroma.core.tasks import spawn
from mnemostroma.integration.body_limit import MIB, BodyLimitMiddleware
from mnemostroma.ipc_channel import channel_exists
from mnemostroma.ipc_pool import IPCPool

logger     = logging.getLogger("mnemostroma.http_proxy")
_ANTHROPIC = "https://api.anthropic.com"
_GEMINI    = "https://generativelanguage.googleapis.com"
_GEMINI_OAI = "https://generativelanguage.googleapis.com/v1beta/openai"

_MNEMO_DIR  = Path.home() / ".mnemostroma"
_PROXY_PID  = _MNEMO_DIR / "proxy.pid"
_SOCKET     = _MNEMO_DIR / "daemon.sock"

_pool: IPCPool | None = None
_cb_inject  = CircuitBreaker("inject",  failure_threshold=3, recovery_timeout=30)
_cb_observe = CircuitBreaker("observe", failure_threshold=5, recovery_timeout=10)

_client: httpx.AsyncClient | None = None


# ── Lifespan ──────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app):
    global _pool, _client
    _MNEMO_DIR.mkdir(parents=True, exist_ok=True)
    _PROXY_PID.write_text(str(os.getpid()))

    # Wait for socket up to 30s — daemon might start slightly later
    for attempt in range(15):
        if channel_exists(_SOCKET):
            break
        logger.info(f"Waiting for daemon socket... ({attempt + 1}/15)")
        await asyncio.sleep(2)
    else:
        logger.warning("Daemon socket not found — starting in degraded mode")

    _pool = IPCPool(str(_SOCKET), size=4)
    try:
        await _pool.start()
    except Exception as e:
        logger.warning(f"IPC pool start failed ({e}) — Circuit Breaker will handle")

    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=300, write=30, pool=10),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20)
    )

    logger.info("HTTP Proxy ready on http://127.0.0.1:8767")
    yield

    _PROXY_PID.unlink(missing_ok=True)
    if _client:
        await _client.aclose()
    await _pool.stop()


# ── Correlation ID ────────────────────────────────────────────────────

def _get_or_create_sid(request: Request) -> tuple[str, bool]:
    """Return (session_id, is_new).
    is_new=True — need to provide X-Session-Id in response headers.
    """
    for h in ("x-session-id", "x-mnemo-session", "x-correlation-id"):
        if sid := request.headers.get(h):
            return sid, False
    if gkey := request.headers.get("x-goog-api-key"):
        return "proxy_" + hashlib.sha256(gkey.encode()).hexdigest()[:16], True
    return "proxy_" + uuid.uuid4().hex[:16], True


# ── Helpers ───────────────────────────────────────────────────────────

def _last_user_text(messages: list) -> str:
    for m in reversed(messages):
        if m.get("role") != "user":
            continue
        c = m.get("content", "")
        if isinstance(c, str):
            return c[:500]
        if isinstance(c, list):
            return " ".join(
                str(b.get("text", "")) for b in c
                if isinstance(b, dict) and b.get("type") == "text"
            )[:500]
    return ""


# ── Memory intent detector ────────────────────────────────────────────
_MEMORY_SIGNALS = [
    "как в прошлый раз", "как мы делали", "как раньше", "помнишь",
    "в прошлой сессии", "мы договорились", "ты говорил", "напомни",
    "last time", "as before", "we agreed", "you said", "remind me",
    "previously", "earlier", "remember when", "like we did",
]

def _detect_memory_intent(text: str) -> float:
    """Score 0.0–1.0: how strongly text references past context."""
    if not text:
        return 0.0
    low = text.lower()
    hits = sum(1 for sig in _MEMORY_SIGNALS if sig in low)
    return min(1.0, hits * 0.4)


def _forward_headers(request: Request) -> dict:
    skip = {"host", "content-length", "transfer-encoding"}
    return {k: v for k, v in request.headers.items() if k.lower() not in skip}


# ── Memory inject (fail-open) ─────────────────────────────────────────

async def _inject_memory(body: dict, sid: str) -> dict:
    intent_score = _detect_memory_intent(_last_user_text(body.get("messages", [])))
    extra_depth = {"deep": True} if intent_score >= 0.4 else {}

    xml = await _cb_inject.call(
        _pool.call,
        "inject",
        {"user_message": _last_user_text(body.get("messages", [])),
         "session_id": sid,
         **extra_depth},
        fallback=None,
    )
    if not xml:
        return body  # fail-open: continue without memory

    body = dict(body)
    sys_prompt = body.get("system", "")
    if isinstance(sys_prompt, list):
        body["system"] = sys_prompt + [{"type": "text", "text": f"\n\n{xml}"}]
    else:
        body["system"] = (str(sys_prompt or "") + "\n\n" + xml).strip()
    return body


# ── Observer feed (via Outbox, fail-open) ─────────────────────────────

_MIN_OBSERVE_CHARS = 20


async def _observe(text: str, sid: str) -> bool:
    """Queue text for the Observer; False if it was skipped or not accepted."""
    if not text or len(text.strip()) < _MIN_OBSERVE_CHARS:
        return False
    result = await _cb_observe.call(
        _pool.call,
        "outbox_put",
        {"session_id": sid, "text": text},
        fallback=None,  # fail-open: data loss on total daemon failure
    )
    return result is not None


# ── Proxy handlers ────────────────────────────────────────────────────

async def _read_body(request: Request) -> dict | Response:
    """Parse the request as a JSON object, or return the 400 response to send."""
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        return Response("Bad JSON", status_code=400)
    if not isinstance(body, dict):
        return Response("Request body must be a JSON object", status_code=400)
    messages = body.get("messages", [])
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        return Response("'messages' must be a list of objects", status_code=400)
    return body


def _upstream_error(error: httpx.HTTPError) -> Response:
    status = 504 if isinstance(error, httpx.TimeoutException) else 502
    logger.warning("upstream request failed: %s", type(error).__name__)
    return Response(
        json.dumps({"error": "upstream request failed"}),
        status_code=status,
        media_type="application/json",
    )


async def proxy_messages(request: Request) -> Response:
    body = await _read_body(request)
    if isinstance(body, Response):
        return body

    sid, is_new = _get_or_create_sid(request)
    body        = await _inject_memory(body, sid)
    streaming   = body.get("stream", False)
    fwd         = _forward_headers(request)
    extra       = {"X-Session-Id": sid} if is_new else {}

    qs   = f"?{request.url.query}" if request.url.query else ""
    path = f"{_ANTHROPIC}/v1/messages{qs}"

    client = _client or httpx.AsyncClient(base_url=_ANTHROPIC)
    if streaming:
        return await _handle_stream(client, path, body, fwd, sid, extra, "anthropic")
    else:
        return await _handle_simple(client, path, body, fwd, sid, extra, "anthropic")


async def proxy_gemini(request: Request) -> Response:
    body = await _read_body(request)
    if isinstance(body, Response):
        return body

    sid, is_new = _get_or_create_sid(request)
    # Gemini streaming uses streamGenerateContent in the URL path
    streaming   = "streamGenerateContent" in request.url.path
    fwd         = _forward_headers(request)
    extra       = {"X-Session-Id": sid} if is_new else {}

    qs   = f"?{request.url.query}" if request.url.query else ""
    path = f"{_GEMINI}{request.url.path}{qs}"

    client = _client or httpx.AsyncClient(base_url=_GEMINI)
    if streaming:
        return await _handle_stream(client, path, body, fwd, sid, extra, "gemini")
    else:
        return await _handle_simple(client, path, body, fwd, sid, extra, "gemini")


async def proxy_gemini_oai(request: Request) -> Response:
    """OpenAI-compatible endpoint → Google generativelanguage.googleapis.com/v1beta/openai"""
    body = await _read_body(request)
    if isinstance(body, Response):
        return body

    sid, is_new = _get_or_create_sid(request)
    streaming   = body.get("stream", False)
    fwd         = _forward_headers(request)
    extra       = {"X-Session-Id": sid} if is_new else {}

    client = _client or httpx.AsyncClient(base_url=_GEMINI_OAI)
    if streaming:
        return await _handle_stream(client, _GEMINI_OAI + "/chat/completions", body, fwd, sid, extra, "oai")
    else:
        return await _handle_simple(client, _GEMINI_OAI + "/chat/completions", body, fwd, sid, extra, "oai")


async def _handle_simple(client, path, body, headers, sid, extra, provider) -> Response:
    for attempt in range(3):
        try:
            resp = await client.post(path, json=body, headers=headers)
        except httpx.HTTPError as e:
            return _upstream_error(e)
        if resp.status_code < 500 or attempt == 2:
            break
        await asyncio.sleep(1 + attempt * 2)
    try:
        data = resp.json()
        if provider == "anthropic":
            text = "".join(
                b.get("text", "") for b in data.get("content", [])
                if b.get("type") == "text"
            )
        elif provider == "oai":
            text = data.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
        else:  # gemini
            text = data["candidates"][0]["content"]["parts"][0].get("text", "")
        if text:
            spawn(_observe(text, sid), "proxy_observe")
    except Exception as e:
        logger.warning("Reply not remembered: unexpected %s format (%r)", provider, e)
    out = {
        k: v for k, v in resp.headers.items()
        # resp.content is already decompressed, so the upstream length no longer applies
        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
    }
    out.update(extra)
    return Response(
        content    = resp.content,
        status_code= resp.status_code,
        headers    = out,
        media_type = resp.headers.get("content-type", "application/json"),
    )


async def _handle_stream(client, path, body, headers, sid, extra, provider) -> Response:
    collected: list[str] = []

    for attempt in range(3):
        stream_ctx = client.stream("POST", path, json=body, headers=headers)
        try:
            resp = await stream_ctx.__aenter__()
        except httpx.HTTPError as e:
            return _upstream_error(e)
        if resp.status_code < 500 or attempt == 2:
            break
        await stream_ctx.__aexit__(None, None, None)
        await asyncio.sleep(1 + attempt * 2)

    async def generate() -> AsyncIterator[bytes]:
        try:
            try:
                async for chunk in resp.aiter_bytes():
                    # Parse SSE to collect text
                    try:
                        for line in chunk.decode(errors="replace").splitlines():
                            if not line.startswith("data: "):
                                continue
                            payload = line[6:].strip()
                            if not payload or payload == "[DONE]":
                                continue
                            ev = json.loads(payload)
                            if provider == "anthropic":
                                if ev.get("type") == "content_block_delta":
                                    d = ev.get("delta", {})
                                    if d.get("type") == "text_delta":
                                        collected.append(d.get("text", ""))
                            elif provider == "oai":
                                text = ev.get("choices", [{}])[0].get("delta", {}).get("content") or ""
                                if text:
                                    collected.append(text)
                            else:  # gemini
                                text = ev["candidates"][0]["content"]["parts"][0].get("text", "")
                                if text:
                                    collected.append(text)
                    except Exception as e:  # keep-alives and "[DONE]" end up here too
                        logger.debug("SSE chunk without text (%s): %r", provider, e)
                    yield chunk
            finally:
                await stream_ctx.__aexit__(None, None, None)
        finally:
            # finally guarantees call even on client disconnect
            spawn(_observe("".join(collected), sid), "proxy_observe")

    return StreamingResponse(
        generate(),
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "text/event-stream"),
        headers={
            "Cache-Control":    "no-cache",
            "X-Accel-Buffering": "no",
            "Connection":       "keep-alive",
            **extra,
        },
    )


async def health(request: Request) -> Response:
    try:
        await _pool.call("ctx_active", {})
        return Response('{"status":"ok", "mcpConfirmed": true}', media_type="application/json")
    except Exception as e:
        logger.warning("health: daemon unreachable: %s", e)
        return Response(
            '{"status":"error"}',
            status_code=503,
            media_type="application/json",
        )


async def capture(request: Request) -> Response:
    """Manually capture text into Mnemostroma RAG.
    Expects JSON: {"text": "...", "session_id": "optional"}
    """
    try:
        data = await request.json()
    except Exception:
        return Response('{"error":"Invalid JSON"}', status_code=400, media_type="application/json")

    text = data.get("text") if isinstance(data, dict) else None
    if not text or not isinstance(text, str):
        return Response('{"error":"Field \'text\' must be a non-empty string"}', status_code=400, media_type="application/json")

    sid = data.get("session_id") or data.get("sid")
    if not sid:
        sid, _ = _get_or_create_sid(request)

    status_code = 200
    reply = {"status": "captured", "session_id": sid}
    if len(text.strip()) < _MIN_OBSERVE_CHARS:
        reply["status"] = "skipped"
        reply["reason"] = f"text is shorter than {_MIN_OBSERVE_CHARS} characters"
    elif not await _observe(text, str(sid)):
        status_code = 503
        reply["status"] = "failed"
        reply["reason"] = "daemon did not accept the text"
    return Response(json.dumps(reply), status_code=status_code, media_type="application/json")


# ── App ───────────────────────────────────────────────────────────────

app = Starlette(
    lifespan=lifespan,
    routes=[
        Route("/v1/messages",             proxy_messages,   methods=["POST"]),
        Route("/v1/chat/completions",     proxy_gemini_oai, methods=["POST"]),
        Route("/v1/models/{path:path}",   proxy_gemini,     methods=["POST"]),
        Route("/v1beta/models/{path:path}", proxy_gemini,   methods=["POST"]),
        Route("/health",                    health,         methods=["GET"]),
        Route("/capture",                   capture,        methods=["POST"]),
    ],
)
# LLM requests may carry images, hence the generous ceiling.
app.add_middleware(BodyLimitMiddleware, max_bytes=32 * MIB)


def _make_socket(port: int) -> socket.socket:
    """SO_REUSEPORT — fast restart without "Address already in use"."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform != "win32":  # on Windows the option would allow stealing the port
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("127.0.0.1", port))
    return sock


async def run(port: int = 8767) -> None:
    logging.basicConfig(level=logging.INFO)
    sock = _make_socket(port)

    _cert = _MNEMO_DIR / "certs" / "passthrough-cert.pem"
    _key  = _MNEMO_DIR / "certs" / "passthrough-key.pem"
    _tls  = _cert.exists() and _key.exists()

    cfg = uvicorn.Config(
        app,
        log_level     = "warning",
        access_log    = False,
        **({"ssl_certfile": str(_cert), "ssl_keyfile": str(_key)} if _tls else {}),
    )
    srv = uvicorn.Server(cfg)
    proto = "https" if _tls else "http"
    logger.info(f"Proxy → {proto}://127.0.0.1:{port}  (TLS={'yes' if _tls else 'no'})")
    logger.info(f"Agent env: ANTHROPIC_BASE_URL={proto}://127.0.0.1:{port}")
    try:
        await srv.serve(sockets=[sock])
    finally:
        sock.close()


if __name__ == "__main__":
    asyncio.run(run(int(sys.argv[1]) if len(sys.argv) > 1 else 8767))
