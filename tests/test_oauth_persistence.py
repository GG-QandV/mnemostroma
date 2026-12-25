# SPDX-License-Identifier: FSL-1.1-MIT
"""OAuth refresh, restart persistence, proxy-mcp streaming, broken routes.json."""
import asyncio
import base64
import gzip
import hashlib
import json
import logging
import re
import stat
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from mnemostroma.integration import mcp_oauth_adapter as oauth
from mnemostroma.integration.tunnel import token as tunnel_token

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "verifier-" + "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
STORES = ("_clients", "_codes", "_tokens", "_grants", "_failed_requests", "_spent_requests")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(oauth, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(tunnel_token, "TUNNEL_TOKEN_PATH", tmp_path / "tunnel_token")
    for name in STORES:
        getattr(oauth, name).clear()
    oauth._register_limit.events.clear()
    oauth._secret_failures.events.clear()
    oauth._state_path = None
    yield
    for name in STORES:
        getattr(oauth, name).clear()
    oauth._register_limit.events.clear()
    oauth._secret_failures.events.clear()
    oauth._state_path = None


def _app(tmp_path, routes=None, routes_text=None):
    path = tmp_path / "routes.json"
    if routes_text is not None:
        path.write_text(routes_text)
    elif routes is not None:
        path.write_text(json.dumps({"routes": routes}))
    return oauth.make_app(routes_config_path=path, watch_interval=0.05)


def _register(c, public=False):
    oauth._register_limit.events.clear()
    payload = {"redirect_uris": [REDIRECT]}
    if public:
        payload["token_endpoint_auth_method"] = "none"
    r = c.post("/register", json=payload)
    assert r.status_code == 201
    return r.json()


def _flow(c, reg):
    page = c.get("/authorize", params={
        "client_id": reg["client_id"], "redirect_uri": REDIRECT,
        "response_type": "code", "code_challenge": CHALLENGE})
    assert page.status_code == 200
    request_id = re.search(r'name="request_id" value="([^"]+)"', page.text).group(1)
    done = c.post("/authorize/confirm", follow_redirects=False,
                  data={"request_id": request_id, "secret": oauth.get_consent_secret()})
    assert done.status_code == 302
    code = re.search(r"code=([^&]+)", done.headers["location"]).group(1)
    r = c.post("/token", data={"code": code, "code_verifier": VERIFIER,
                               "client_id": reg["client_id"],
                               "client_secret": reg.get("client_secret", "")})
    assert r.status_code == 200
    return r.json()


def _refresh(c, reg, refresh_token, client_id=None, secret=None):
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": reg["client_id"] if client_id is None else client_id,
            "client_secret": reg.get("client_secret", "") if secret is None else secret}
    return c.post("/token", data=data)


def _mcp_status(c, access_token):
    return c.post("/mcp/chatgpt", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  headers={"Accept": "application/json",
                           "Authorization": f"Bearer {access_token}"}).status_code


def _grant_id(refresh_token):
    return refresh_token.split(".", 1)[0]


def _clear_stores():
    for name in STORES:
        getattr(oauth, name).clear()


# ── 1. refresh_token grant ────────────────────────────────────────────────────

def test_code_exchange_returns_refresh_and_it_rotates(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        assert tokens["access_token"] and tokens["refresh_token"]
        assert _mcp_status(c, tokens["access_token"]) == 200
        renewed = _refresh(c, reg, tokens["refresh_token"])
        assert renewed.status_code == 200
        assert renewed.json()["refresh_token"] != tokens["refresh_token"]
        assert renewed.json()["access_token"] != tokens["access_token"]
        assert _mcp_status(c, renewed.json()["access_token"]) == 200


def test_public_client_refreshes_without_secret(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c, public=True)
        assert "client_secret" not in reg
        tokens = _flow(c, reg)
        renewed = _refresh(c, reg, tokens["refresh_token"], secret="")
        assert renewed.status_code == 200
        assert renewed.json()["access_token"]


def test_confidential_client_needs_right_secret_and_grant_survives(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        assert _refresh(c, reg, tokens["refresh_token"], secret="wrong").status_code == 401
        assert _refresh(c, reg, tokens["refresh_token"], secret="").status_code == 401
        assert _refresh(c, reg, tokens["refresh_token"]).status_code == 200


def test_refresh_rejects_unknown_client_and_other_client(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        other = _register(c)
        tokens = _flow(c, reg)
        assert _refresh(c, reg, tokens["refresh_token"], client_id="no-such-client").status_code == 401
        r = _refresh(c, reg, tokens["refresh_token"],
                     client_id=other["client_id"], secret=other["client_secret"])
        assert r.status_code == 400


def test_refresh_rejects_garbage_unknown_and_expired(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        assert _refresh(c, reg, "garbage-no-dot").status_code == 400
        assert _refresh(c, reg, "unknown-grant-id.whatever").status_code == 400
        assert _refresh(c, reg, "").status_code == 400
        oauth._grants[_grant_id(tokens["refresh_token"])]["expires"] = time.time() - 1
        assert _refresh(c, reg, tokens["refresh_token"]).status_code == 400


# ── 2. rotation / reuse ───────────────────────────────────────────────────────

def test_old_refresh_token_retry_within_window_works(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        _refresh(c, reg, tokens["refresh_token"]).json()
        retry = _refresh(c, reg, tokens["refresh_token"])
        assert retry.status_code == 200
        assert _mcp_status(c, retry.json()["access_token"]) == 200
        assert _grant_id(retry.json()["refresh_token"]) == _grant_id(tokens["refresh_token"])


def test_late_reuse_of_old_refresh_revokes_only_that_grant(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        reg_a = _register(c)
        tokens_a = _flow(c, reg_a)
        renewed_a = _refresh(c, reg_a, tokens_a["refresh_token"]).json()
        reg_b = _register(c)
        tokens_b = _flow(c, reg_b)
        grant = oauth._grants[_grant_id(tokens_a["refresh_token"])]
        grant["rotated"] -= oauth.REFRESH_RETRY_SEC + 1
        assert _refresh(c, reg_a, tokens_a["refresh_token"]).status_code == 400
        assert _grant_id(tokens_a["refresh_token"]) not in oauth._grants
        assert _refresh(c, reg_a, renewed_a["refresh_token"]).status_code in (400, 401)
        assert _mcp_status(c, tokens_a["access_token"]) == 401
        assert _mcp_status(c, renewed_a["access_token"]) == 401
        assert _mcp_status(c, tokens_b["access_token"]) == 200
        assert _refresh(c, reg_b, tokens_b["refresh_token"]).status_code == 200


# ── 3. load_state persistence ─────────────────────────────────────────────────

def _state_path(tmp_path):
    return tmp_path / "oauth_state.json"


def test_state_roundtrip_restores_access_and_refresh(tmp_path):
    path = _state_path(tmp_path)
    oauth.load_state(path)
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        assert path.exists()
        _clear_stores()
        assert _mcp_status(c, tokens["access_token"]) == 401
        oauth.load_state(path)
        assert oauth._clients[reg["client_id"]].get("approved") is True
        assert _mcp_status(c, tokens["access_token"]) == 200
        assert _refresh(c, reg, tokens["refresh_token"]).status_code == 200


def test_state_file_mode_and_no_raw_secrets(tmp_path):
    path = _state_path(tmp_path)
    oauth.load_state(path)
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        raw = path.read_text(encoding="utf-8")
        refresh_secret = tokens["refresh_token"].split(".", 1)[1]
        for secret in (tokens["access_token"], tokens["refresh_token"], refresh_secret,
                       reg["client_secret"], oauth.get_consent_secret()):
            assert secret not in raw
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        data = json.loads(raw)
        token_hash = next(iter(data["tokens"]))
        grant_hash = next(iter(data["grants"].values()))["refresh"]
        assert _mcp_status(c, token_hash) == 401
        assert _mcp_status(c, grant_hash) == 401


def test_unapproved_clients_are_not_saved(tmp_path):
    path = _state_path(tmp_path)
    oauth.load_state(path)
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        _flow(c, reg)
        stranger = _register(c)
        oauth._save_state()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert set(data["clients"]) == {reg["client_id"]}
        assert stranger["client_id"] not in data["clients"]


def test_expired_and_approved_without_tokens_vanish_on_load(tmp_path):
    path = _state_path(tmp_path)
    past = time.time() - 10
    data = {
        "owner": oauth._owner_mark(),
        "clients": {
            "approved-no-token": {"approved": True, "redirect_uris": [REDIRECT]},
            "expired-client": {"approved": True, "redirect_uris": [REDIRECT]},
        },
        "tokens": {"deadhash": {"client_id": "expired-client", "expires": past, "grant": "dead-grant"}},
        "grants": {"dead-grant": {"client_id": "expired-client", "refresh": "x",
                                  "previous": None, "rotated": past, "expires": past}},
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    oauth.load_state(path)
    assert oauth._clients == {} and oauth._tokens == {} and oauth._grants == {}


def test_changed_consent_secret_invalidates_saved_state(tmp_path):
    path = _state_path(tmp_path)
    oauth.load_state(path)
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        tokens = _flow(c, reg)
        _clear_stores()
        (tmp_path / "oauth_consent_secret").write_text("a-different-consent-secret\n", encoding="utf-8")
        oauth.load_state(path)
        assert oauth._clients == {} and oauth._tokens == {} and oauth._grants == {}
        assert _mcp_status(c, tokens["access_token"]) == 401


@pytest.mark.parametrize("content", ["not-json-MARKER", "", "[]", "123"])
def test_corrupt_state_does_not_crash_or_leak(tmp_path, caplog, content):
    path = _state_path(tmp_path)
    path.write_text(content, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=oauth.logger.name):
        oauth.load_state(path)
    assert oauth._clients == {} and oauth._tokens == {} and oauth._grants == {}
    assert "unusable" in caplog.text
    assert "MARKER" not in caplog.text


def test_wrong_shape_state_does_not_crash_or_leak(tmp_path, caplog):
    path = _state_path(tmp_path)
    payload = {"owner": oauth._owner_mark(), "clients": 123, "tokens": {}, "grants": {}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=oauth.logger.name):
        oauth.load_state(path)
    assert oauth._clients == {} and oauth._tokens == {} and oauth._grants == {}
    assert "unusable" in caplog.text


def test_unreadable_state_does_not_crash(tmp_path, caplog):
    directory = tmp_path / "state-is-a-directory"
    directory.mkdir()
    with caplog.at_level(logging.WARNING, logger=oauth.logger.name):
        oauth.load_state(directory)
    assert "unusable" in caplog.text


def test_without_load_state_nothing_is_written(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        _flow(c, _register(c))
    assert list(tmp_path.rglob("oauth_state.json")) == []
    assert list(tmp_path.rglob("*.tmp")) == []


def test_failed_write_does_not_break_token_response(tmp_path, caplog):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    oauth.load_state(blocker / "oauth_state.json")
    with caplog.at_level(logging.WARNING, logger=oauth.logger.name):
        with TestClient(_app(tmp_path)) as c:
            reg = _register(c)
            tokens = _flow(c, reg)
            assert _mcp_status(c, tokens["access_token"]) == 200
    assert "not saved" in caplog.text


# ── 4. proxy-mcp streaming ────────────────────────────────────────────────────

def _patch_upstream(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(oauth.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def _scope(method):
    return {"type": "http", "method": method, "path": "/up", "headers": [
        (b"host", b"test"), (b"content-type", b"application/json"),
        (b"x-keep", b"1"), (b"authorization", b"Bearer should-not-forward")]}


async def test_proxy_mcp_get_streams_chunks_and_closes_upstream_on_disconnect(monkeypatch):
    closed = []
    response_closed = []
    first_sent = asyncio.Event()

    class TrackingStream(httpx.AsyncByteStream):
        def __init__(self):
            self._gen = self._make()

        async def _make(self):
            try:
                yield b"data: one\n\n"
                await asyncio.Event().wait()
            finally:
                closed.append(True)

        async def __aiter__(self):
            async for chunk in self._gen:
                yield chunk

        async def aclose(self):
            response_closed.append(True)
            await self._gen.aclose()

    def handler(request):
        return httpx.Response(200, stream=TrackingStream(),
                              headers={"content-type": "text/event-stream", "x-stream": "yes"})

    _patch_upstream(monkeypatch, handler)
    sent = []

    async def send(message):
        sent.append(message)
        if message.get("body") == b"data: one\n\n":
            first_sent.set()

    disconnected = asyncio.Event()
    calls = {"n": 0}

    async def receive():
        calls["n"] += 1
        if calls["n"] == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    handle = oauth._make_proxy_mcp_handler("http://up.invalid")
    task = asyncio.create_task(handle(_scope("GET"), receive, send))
    await asyncio.wait_for(first_sent.wait(), 1)
    bodies = [m.get("body", b"") for m in sent if m["type"] == "http.response.body"]
    assert bodies == [b"data: one\n\n"]
    assert not task.done()
    disconnected.set()
    await asyncio.wait_for(task, 1)
    assert closed == [True]
    assert response_closed == [True]


async def test_proxy_mcp_post_keeps_status_headers_and_decodes_gzip(monkeypatch):
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["body"] = request.content
        seen["x-keep"] = request.headers.get("x-keep")
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(201, content=gzip.compress(b'{"ok": true}'), headers={
            "content-encoding": "gzip", "content-type": "application/json",
            "x-custom": "yes", "content-length": "999"})

    _patch_upstream(monkeypatch, handler)
    sent = []
    delivered = {"done": False}

    async def send(message):
        sent.append(message)

    async def receive():
        if delivered["done"]:
            return {"type": "http.disconnect"}
        delivered["done"] = True
        return {"type": "http.request", "body": b'{"ping": 1}', "more_body": False}

    handle = oauth._make_proxy_mcp_handler("http://up.invalid")
    await handle(_scope("POST"), receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode(): v.decode() for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert start["status"] == 201
    assert headers["x-custom"] == "yes" and headers["content-type"] == "application/json"
    assert "content-encoding" not in headers and "content-length" not in headers
    assert body == b'{"ok": true}'
    assert seen == {"method": "POST", "body": b'{"ping": 1}', "x-keep": "1", "authorization": None}


# ── 5. broken routes.json / _mtime ────────────────────────────────────────────

def test_make_app_broken_routes_serves_builtin_and_requires_login(tmp_path):
    app = _app(tmp_path, routes_text="{broken json")
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
        assert c.post("/mcp/chatgpt", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
        assert "/mcp" in app.state.route_config.routes
        assert app.state.route_config.routes["/mcp"]["auth"] == ["oauth"]


def test_make_app_repaired_routes_file_is_picked_up(tmp_path):
    routes_path = tmp_path / "routes.json"
    routes_path.write_text("{broken json", encoding="utf-8")
    app = _app(tmp_path, routes_text="{broken json")
    with TestClient(app) as c:
        assert c.get("/custom").status_code == 404
        routes_path.write_text(json.dumps({"routes": {
            "/custom": {"auth": ["none"], "transport": "streamable-http", "client": "x"}}}),
            encoding="utf-8")
        asyncio.run(app.state.watcher._reload())
        assert c.get("/custom").status_code == 200


def test_mtime_missing_and_permission_error(tmp_path, monkeypatch):
    assert oauth._mtime(tmp_path / "absent") == 0.0

    def denied(self, **kwargs):
        raise PermissionError("denied-marker")

    monkeypatch.setattr(Path, "stat", denied)
    assert oauth._mtime(tmp_path / "whatever") == 0.0
