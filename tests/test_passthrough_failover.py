# SPDX-License-Identifier: FSL-1.1-MIT
"""Failover tests: Anthropic → OpenModel in proxy_passthrough.

See docs/proxy/SPEC_passthrough_failover.md.

Transports are mocked via httpx.MockTransport — no network. Each test drives
handle_request() through an ASGI-like call path and asserts:
  - failover triggers only on the documented statuses / transport errors
  - retry exactly once, model rewritten, authorization dropped, x-api-key set
  - no retry mid-stream, no retry for non-messages paths, no retry without key
"""
from __future__ import annotations

import json

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response

from mnemostroma.integration import proxy_passthrough as pp


def _reset_metrics() -> None:
    for k in ("failover_attempts", "failover_ok", "failover_failed"):
        pp._metrics[k] = 0


def _set_key(value: str | None) -> None:
    pp._FALLBACK_KEY = value


def _body(model: str = "claude-sonnet-4-5") -> bytes:
    return json.dumps(
        {
            "model": model,
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode()


def _make_http_response(
    status: int, json_body: dict | None = None, content_type: str = "application/json"
) -> httpx.Response:
    content = json.dumps(json_body or {}).encode()
    return httpx.Response(
        status, headers={"content-type": content_type}, content=content
    )


def _handler(status: int, *, fallback_status: int | None = None, saw_fallback=None):
    """MockTransport handler: returns status for /messages, tracks fallback call."""
    async def handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        if "anthropic" in host:
            return _make_http_response(status)
        # openmodel fallback
        if saw_fallback is not None:
            saw_fallback["called"] = True
            saw_fallback["headers"] = dict(req.headers)
            saw_fallback["body"] = json.loads(req.content)
        fb_status = fallback_status if fallback_status is not None else 200
        return _make_http_response(fb_status)
    return handler


async def _run(
    status: int,
    *,
    fallback_status: int | None = None,
    key: str = "om-test-key",
    method: str = "POST",
    path: str = "/v1/messages",
    body: bytes | None = None,
    saw_fallback: dict | None = None,
) -> Response:
    """Drive handle_request with a mock transport injected via monkeypatch on client."""
    _reset_metrics()
    _set_key(key)

    handler = _handler(
        status, fallback_status=fallback_status, saw_fallback=saw_fallback
    )
    transport = httpx.MockTransport(handler)

    # Patch the AsyncClient factory so the proxy's internal client uses our transport.
    original = pp.httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    pp.httpx.AsyncClient = _client_factory  # type: ignore
    try:
        scope = {
            "type": "http", "method": method, "path": path,
            "headers": [
                (b"host", b"localhost:8767"),
                (b"content-type", b"application/json"),
                (b"authorization", b"Bearer sk-anthropic"),
            ],
            "query_string": b"",
            "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8767),
            "scheme": "http", "http_version": "1.1",
        }
        req = Request(scope)
        # Request body is read by handle_request via await request.body(); preload it.
        req._body = body or _body()
        return await pp.handle_request(req)
    finally:
        pp.httpx.AsyncClient = original  # type: ignore[misc]
        _set_key(None)


@pytest.mark.asyncio
async def test_primary_200_no_failover():
    resp = await _run(200)
    assert resp.status_code == 200
    assert pp._metrics["failover_attempts"] == 0


@pytest.mark.asyncio
async def test_primary_529_fails_over():
    saw = {}
    resp = await _run(529, saw_fallback=saw)
    assert resp.status_code == 200
    assert pp._metrics["failover_attempts"] == 1
    assert pp._metrics["failover_ok"] == 1
    assert saw.get("called") is True


@pytest.mark.asyncio
async def test_primary_connect_error_fails_over():
    # ConnectError from client.send; simulate via handler raising.
    async def boom_or_ok(req: httpx.Request) -> httpx.Response:
        if "anthropic" in req.url.host:
            raise httpx.ConnectError("boom", request=req)
        return _make_http_response(200)

    _reset_metrics()
    _set_key("om-test-key")
    transport = httpx.MockTransport(boom_or_ok)
    original = pp.httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    pp.httpx.AsyncClient = _client_factory  # type: ignore
    try:
        scope = {
            "type": "http", "method": "POST", "path": "/v1/messages",
            "headers": [
                (b"host", b"localhost:8767"),
                (b"content-type", b"application/json"),
            ],
            "query_string": b"", "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8767), "scheme": "http", "http_version": "1.1",
        }
        req = Request(scope)
        req._body = _body()
        resp = await pp.handle_request(req)
        assert resp.status_code == 200
        assert pp._metrics["failover_attempts"] == 1
        assert pp._metrics["failover_ok"] == 1
    finally:
        pp.httpx.AsyncClient = original  # type: ignore[misc]
        _set_key(None)


@pytest.mark.asyncio
async def test_primary_400_no_failover():
    resp = await _run(400)
    assert resp.status_code == 400
    assert pp._metrics["failover_attempts"] == 0


@pytest.mark.asyncio
async def test_primary_404_no_failover():
    resp = await _run(404)
    assert resp.status_code == 404
    assert pp._metrics["failover_attempts"] == 0


@pytest.mark.asyncio
async def test_both_529_client_gets_primary_error():
    resp = await _run(529, fallback_status=529)
    assert resp.status_code == 529
    assert pp._metrics["failover_attempts"] == 1
    assert pp._metrics["failover_failed"] == 1


@pytest.mark.asyncio
async def test_fallback_headers_x_api_key_and_no_authorization():
    saw = {}
    await _run(529, saw_fallback=saw)
    assert saw.get("headers", {}).get("x-api-key") == "om-test-key"
    assert "authorization" not in {k.lower() for k in saw.get("headers", {})}


@pytest.mark.asyncio
async def test_fallback_body_model_rewritten():
    saw = {}
    await _run(529, saw_fallback=saw, body=_body(model="claude-sonnet-4-5"))
    assert saw.get("body", {}).get("model") == pp._FALLBACK_MODEL
    assert saw.get("body", {}).get("max_tokens") == 10


@pytest.mark.asyncio
async def test_no_key_no_failover():
    resp = await _run(529, key=None)
    assert resp.status_code == 529
    assert pp._metrics["failover_attempts"] == 0


@pytest.mark.asyncio
async def test_stream_break_mid_stream_no_retry():
    # A response that claims event-stream and dies mid-read must NOT retry.
    _reset_metrics()
    _set_key("om-test-key")

    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"event: message_start\ndata: {}\n\n",
        )

    transport = httpx.MockTransport(handler)
    original = pp.httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    pp.httpx.AsyncClient = _client_factory  # type: ignore
    try:
        scope = {
            "type": "http", "method": "POST", "path": "/v1/messages",
            "headers": [
                (b"host", b"localhost:8767"),
                (b"content-type", b"application/json"),
            ],
            "query_string": b"", "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8767), "scheme": "http", "http_version": "1.1",
        }
        req = Request(scope)
        req._body = _body()
        resp = await pp.handle_request(req)
        # StreamingResponse returned; no retry should have happened.
        assert pp._metrics["failover_attempts"] == 0
        assert resp.status_code == 200
    finally:
        pp.httpx.AsyncClient = original  # type: ignore[misc]
        _set_key(None)


@pytest.mark.asyncio
async def test_non_messages_path_no_failover():
    resp = await _run(529, path="/v1/models")
    assert resp.status_code == 529
    assert pp._metrics["failover_attempts"] == 0


@pytest.mark.asyncio
async def test_retry_exactly_once():
    # fallback returns 529 once; client must receive primary error, attempts == 1.
    resp = await _run(529, fallback_status=529)
    assert pp._metrics["failover_attempts"] == 1
    assert pp._metrics["failover_failed"] == 1
    assert resp.status_code == 529
