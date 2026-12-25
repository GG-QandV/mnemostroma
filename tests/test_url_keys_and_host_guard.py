# SPDX-License-Identifier: FSL-1.1-MIT
"""Link keys in URLs, direct-local raw tokens, host guard, CORS scoping."""
import json
import re
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import httpx
import pytest
import respx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from mnemostroma.integration.common import (
    link_token,
    query_has_token,
    request_has_token,
    without_token_params,
)
from mnemostroma.integration import mcp_http_adapter, mcp_oauth_adapter as oauth
from mnemostroma.integration import mcp_sse_adapter as sse_ad
from mnemostroma.integration import http_read_adapter as hra
from mnemostroma.integration.tunnel import state as tunnel_state

TOKEN = "url-token-XYZ-123"
TUNNEL = "tunnel-token-ABC-456"
REMOTE = "https://mem.example.com"
LOCAL = "http://127.0.0.1"


def make_req(headers=None, query=None, host="mem.example.com"):
    hdrs = {"host": host}
    hdrs.update(headers or {})
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs.items()],
        "query_string": urlencode(query or {}).encode(),
        "client": ("127.0.0.1", 12345),
    }
    return Request(scope)


@pytest.fixture(autouse=True)
def clear_env(monkeypatch):
    monkeypatch.delenv("MNEMO_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MNEMO_CORS_ORIGINS", raising=False)


@pytest.fixture
def tunnel_files(tmp_path, monkeypatch):
    url_file = tmp_path / "tunnel_url"
    urls_dir = tmp_path / "tunnel_urls"
    urls_dir.mkdir()
    monkeypatch.setattr(tunnel_state, "_URL_FILE", url_file)
    monkeypatch.setattr(tunnel_state, "_URLS_DIR", urls_dir)
    return url_file, urls_dir


# ── 1. link_token ─────────────────────────────────────────────────────────────

def test_link_token_deterministic_urlsafe_and_distinct():
    key = link_token(TOKEN)
    assert key == link_token(TOKEN)
    assert key != TOKEN and TOKEN not in key
    assert re.fullmatch(r"[A-Za-z0-9_-]+", key)
    assert link_token("other-token") != key
    assert link_token(TOKEN + "x") != key


def test_link_token_empty():
    assert link_token("") == ""
    assert link_token(None) == ""


# ── 2. query_has_token / request_has_token ────────────────────────────────────

def test_link_key_accepted_from_anywhere():
    key = link_token(TOKEN)
    for host in ("mem.example.com", "127.0.0.1", "evil.example"):
        req = make_req(query={"token": key}, host=host)
        assert query_has_token(req, TOKEN, "token") is True
        assert request_has_token(req, TOKEN, "token") is True


@pytest.mark.parametrize("host", [
    "127.0.0.1", "127.0.0.1:8765", "localhost", "localhost:8765",
    "[::1]", "[::1]:8765", "LOCALHOST:8765",
])
def test_raw_token_accepted_only_on_direct_local_host(host):
    req = make_req(query={"token": TOKEN}, host=host)
    assert query_has_token(req, TOKEN, "token") is True


@pytest.mark.parametrize("host", ["mem.example.com", "evil.example", "testserver", "127.0.0.1.evil.example"])
def test_raw_token_refused_remotely(host):
    req = make_req(query={"token": TOKEN}, host=host)
    assert query_has_token(req, TOKEN, "token") is False
    assert request_has_token(req, TOKEN, "token") is False


@pytest.mark.parametrize("fwd", [
    "x-forwarded-for", "x-forwarded-host", "x-real-ip", "cf-connecting-ip", "forwarded",
])
def test_raw_token_refused_when_forwarded(fwd):
    req = make_req(headers={fwd: "203.0.113.9"}, query={"token": TOKEN}, host="127.0.0.1:8765")
    assert query_has_token(req, TOKEN, "token") is False
    key_req = make_req(headers={fwd: "203.0.113.9"}, query={"token": link_token(TOKEN)}, host="127.0.0.1")
    assert query_has_token(key_req, TOKEN, "token") is True


def test_link_key_refused_in_headers_raw_header_accepted_remotely():
    key = link_token(TOKEN)
    for headers in ({"Authorization": f"Bearer {key}"}, {"api-key": key}):
        assert request_has_token(make_req(headers=headers), TOKEN, "token") is False
        assert request_has_token(make_req(headers=headers, host="127.0.0.1"), TOKEN, "token") is False
    assert request_has_token(make_req(headers={"Authorization": f"Bearer {TOKEN}"}), TOKEN, "token") is True
    assert request_has_token(make_req(headers={"api-key": TOKEN}), TOKEN, "token") is True


def test_empty_server_token_rejects_everything():
    for query in ({"token": ""}, {"token": link_token("")}, {"token": TOKEN}):
        assert request_has_token(make_req(query=query, host="127.0.0.1"), "", "token") is False
    assert request_has_token(make_req(headers={"Authorization": "Bearer "}, host="127.0.0.1"), "", "token") is False
    assert request_has_token(make_req(headers={"api-key": ""}, host="127.0.0.1"), "", "token") is False
    assert query_has_token(make_req(query={"token": ""}), "", "token") is False


def test_non_ascii_never_raises_and_never_matches():
    req = make_req(headers={"Authorization": "Bearer tökén"}, query={"token": "tökén"}, host="127.0.0.1")
    assert request_has_token(req, TOKEN, "token") is False
    assert query_has_token(req, "tökén-other", "token") is False
    assert query_has_token(make_req(query={"token": TOKEN}, host="127.0.0.1"), "tökén", "token") is False


# ── 3. Same rule through real apps ────────────────────────────────────────────

@pytest.fixture
def fake_sm():
    sm = MagicMock()

    async def handle(scope, receive, send):
        await JSONResponse({"ok": True})(scope, receive, send)

    sm.handle_request = AsyncMock(side_effect=handle)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=None)
    sm.run = MagicMock(return_value=cm)
    return sm


def test_http_adapter_raw_local_link_remote(monkeypatch, fake_sm):
    monkeypatch.setattr(mcp_http_adapter, "TOKEN", TOKEN)
    monkeypatch.setenv("MNEMO_ALLOWED_HOSTS", "mem.example.com")
    app = mcp_http_adapter.make_mcp_app()
    app.state.sm = fake_sm
    key = link_token(TOKEN)
    # No lifespan: app.state.sm stays the fake (see test_mcp_http_adapter_patch).
    local = TestClient(app, base_url=LOCAL, raise_server_exceptions=False)
    assert local.get("/mcp", params={"token": TOKEN}).status_code == 200
    assert local.get("/mcp", params={"token": key}).status_code == 200
    remote = TestClient(app, base_url=REMOTE, raise_server_exceptions=False)
    assert remote.get("/mcp", params={"token": TOKEN}).status_code == 401
    assert remote.get("/mcp", params={"token": key}).status_code == 200
    assert remote.get("/mcp", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    assert remote.get("/mcp", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


class _FakeSSEServer:
    async def run(self, *args):
        return None

    def create_initialization_options(self):
        return object()


class _FakeSSETransport:
    """Stand-in for the SSE transport only; auth, routing and HostGuard stay real."""

    @staticmethod
    @asynccontextmanager
    async def connect_sse(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [[b"content-type", b"text/event-stream"]]})
        yield (object(), object())
        await send({"type": "http.response.body", "body": b""})


def _fake_sse(monkeypatch):
    monkeypatch.setattr(sse_ad, "sse", _FakeSSETransport())
    monkeypatch.setattr(sse_ad, "_make_mcp_server", lambda conductor=None: _FakeSSEServer())


def test_sse_adapter_raw_local_link_remote(monkeypatch):
    monkeypatch.setattr(sse_ad, "TOKEN", TOKEN)
    _fake_sse(monkeypatch)
    monkeypatch.setenv("MNEMO_ALLOWED_HOSTS", "mem.example.com")
    app = sse_ad.make_mcp_app()
    key = link_token(TOKEN)
    local = TestClient(app, base_url=LOCAL, raise_server_exceptions=False)
    assert local.get("/sse", params={"token": TOKEN}).status_code == 200
    assert local.get("/sse", params={"token": key}).status_code == 200
    remote = TestClient(app, base_url=REMOTE, raise_server_exceptions=False)
    assert remote.get("/sse", params={"token": TOKEN}).status_code == 401
    assert remote.get("/sse", params={"token": key}).status_code == 200


def test_http_read_adapter_raw_local_link_remote(monkeypatch):
    monkeypatch.setattr(hra, "TOKEN", TOKEN)
    monkeypatch.setattr(hra, "safe_ipc_call", AsyncMock(return_value={"items": []}))
    app = hra.make_http_read_app()
    body = {"query": "q"}
    with TestClient(app, base_url=LOCAL, raise_server_exceptions=False) as c:
        assert c.post("/memory/ctx/semantic", params={"token": TOKEN}, json=body).status_code == 200
    # TrustedHostMiddleware pins this app to local hosts plus testserver,
    # so testserver is the reachable non-local host here.
    with TestClient(app, base_url="http://testserver", raise_server_exceptions=False) as c:
        assert c.post("/memory/ctx/semantic", params={"token": TOKEN}, json=body).status_code == 401
        assert c.post("/memory/ctx/semantic", params={"token": link_token(TOKEN)}, json=body).status_code == 200
        assert c.post("/memory/ctx/semantic", headers={"api-key": link_token(TOKEN)}, json=body).status_code == 401
        assert c.post("/memory/ctx/semantic", params={"token": TOKEN},
                      headers={"x-forwarded-for": "203.0.113.9"}, json=body).status_code == 401


def _oauth_app(monkeypatch, tmp_path, fake_sm):
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({
        "watcher": {"interval": 3600, "backend": "polling"},
        "routes": {"/key": {"auth": ["api_key"], "client": "key", "transport": "streamable-http"}},
    }))
    monkeypatch.setattr(oauth, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(oauth, "get_or_create_tunnel_token", lambda: TUNNEL)
    monkeypatch.setattr(oauth, "StreamableHTTPSessionManager", lambda **kw: fake_sm)
    return oauth.make_app(routes_config_path=routes)


def test_oauth_adapter_bearer_and_api_key_modes(monkeypatch, tmp_path, fake_sm):
    app = _oauth_app(monkeypatch, tmp_path, fake_sm)
    key = link_token(TUNNEL)
    with TestClient(app, base_url=LOCAL, raise_server_exceptions=False) as c:
        assert c.get("/mcp/grok", params={"token": TUNNEL}).status_code == 200
        assert c.get("/mcp/grok", params={"token": key}).status_code == 200
        assert c.get("/key", params={"api_key": TUNNEL}).status_code == 200
        assert c.get("/key", params={"api_key": key}).status_code == 200
    with TestClient(app, base_url=REMOTE, raise_server_exceptions=False) as c:
        assert c.get("/mcp/grok", params={"token": TUNNEL}).status_code == 401
        assert c.get("/mcp/grok", params={"token": key}).status_code == 200
        assert c.get("/key", params={"api_key": TUNNEL}).status_code == 401
        assert c.get("/key", params={"api_key": key}).status_code == 200
        assert c.get("/key", params={"token": key}).status_code == 401
        assert c.get("/key", headers={"api-key": key}).status_code == 401
        assert c.get("/key", headers={"api-key": TUNNEL}).status_code == 200


def test_oauth_auth_selector_units(monkeypatch):
    monkeypatch.setattr(oauth, "get_or_create_tunnel_token", lambda: TUNNEL)
    key = link_token(TUNNEL)
    bearer = oauth.AuthSelector([oauth.AuthMode.BEARER])
    apikey = oauth.AuthSelector([oauth.AuthMode.API_KEY])
    assert bearer.check(make_req(query={"api_key": TUNNEL}, host="127.0.0.1"), {}) is True
    assert bearer.check(make_req(query={"api_key": TUNNEL}), {}) is False
    assert bearer.check(make_req(query={"api_key": key}), {}) is True
    assert apikey.check(make_req(query={"api_key": key}), {}) is True
    assert apikey.check(make_req(query={"token": key}), {}) is False
    assert apikey.check(make_req(headers={"Authorization": f"Bearer {TUNNEL}"}), {}) is False


# ── 4. HostGuardMiddleware ────────────────────────────────────────────────────

@pytest.fixture(params=["http", "sse"])
def guarded_app(request, monkeypatch):
    monkeypatch.setattr(mcp_http_adapter, "TOKEN", TOKEN)
    monkeypatch.setattr(sse_ad, "TOKEN", TOKEN)
    monkeypatch.setattr(mcp_http_adapter, "safe_ipc_call", AsyncMock(return_value={}))
    monkeypatch.setattr(sse_ad, "safe_ipc_call", AsyncMock(return_value={}))
    if request.param == "http":
        return mcp_http_adapter.make_mcp_app()
    return sse_ad.make_mcp_app()


def _health(guarded_app, host=None):
    headers = {"host": host} if host is not None else {}
    client = TestClient(guarded_app, base_url=LOCAL, raise_server_exceptions=False)
    return client.get("/health", headers=headers)


@pytest.mark.parametrize("host", [
    "127.0.0.1", "127.0.0.1:8768", "localhost", "localhost:8765",
    "[::1]", "[::1]:8765", "192.168.1.20", "192.168.1.20:9000",
    "[2001:db8::1]", "[2001:db8::1]:9000", "10.0.0.9:8080",
])
def test_host_guard_allows_local_and_ip_literals(guarded_app, tunnel_files, host):
    assert _health(guarded_app, host).status_code == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:9000", "127.0.0.1.evil.example", "127.0.0.1.evil.example:9000"])
def test_host_guard_rejects_unknown_hosts(guarded_app, tunnel_files, host):
    assert _health(guarded_app, host).status_code == 403


def test_host_guard_rejects_empty_host(guarded_app, tunnel_files):
    assert _health(guarded_app, "").status_code == 403


def test_host_guard_allows_tunnel_file_hosts(guarded_app, tunnel_files):
    url_file, urls_dir = tunnel_files
    url_file.write_text("https://tunnel-one.example\n")
    (urls_dir / "user-me.txt").write_text("https://tunnel-two.example/sse\n")
    assert _health(guarded_app, "tunnel-one.example").status_code == 200
    assert _health(guarded_app, "tunnel-two.example:8443").status_code == 200
    assert _health(guarded_app, "tunnel-three.example").status_code == 403


def test_host_guard_allows_env_hosts(guarded_app, tunnel_files, monkeypatch):
    monkeypatch.setenv("MNEMO_ALLOWED_HOSTS", "extra.example, other.example")
    assert _health(guarded_app, "extra.example").status_code == 200
    assert _health(guarded_app, "other.example:9000").status_code == 200


def test_known_tunnel_hosts_reads_only_and_survives_garbage(tmp_path, monkeypatch):
    url_file = tmp_path / "tunnel_url"
    urls_dir = tmp_path / "tunnel_urls"
    urls_dir.mkdir()
    monkeypatch.setattr(tunnel_state, "_URL_FILE", url_file)
    monkeypatch.setattr(tunnel_state, "_URLS_DIR", urls_dir)
    url_file.write_text("not a url at all\n\nhttps://flat.example/path\n::::\n")
    (urls_dir / "user-a.txt").write_text("https://userhost.example\n")
    (urls_dir / "other.txt").write_text("https://ignored.example\n")
    before = {p: p.read_text() for p in (url_file, urls_dir / "user-a.txt", urls_dir / "other.txt")}
    assert tunnel_state.known_tunnel_hosts() == {"flat.example", "userhost.example"}
    assert {p: p.read_text() for p in before} == before


def test_known_tunnel_hosts_missing_files(tmp_path, monkeypatch):
    monkeypatch.setattr(tunnel_state, "_URL_FILE", tmp_path / "absent")
    monkeypatch.setattr(tunnel_state, "_URLS_DIR", tmp_path / "absent-dir")
    assert tunnel_state.known_tunnel_hosts() == set()


# ── 5. PrivateNetworkAccessMiddleware ─────────────────────────────────────────

@pytest.fixture
def pna_client(monkeypatch):
    monkeypatch.setattr(mcp_http_adapter, "safe_ipc_call", AsyncMock(return_value={}))
    app = mcp_http_adapter.make_mcp_app()
    return TestClient(app, base_url=LOCAL, raise_server_exceptions=False)


def _preflight(client, origin):
    return client.options("/health", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Private-Network": "true",
    })


def test_pna_evil_origin_gets_no_allow_origin(pna_client):
    resp = _preflight(pna_client, "https://evil.example")
    assert "access-control-allow-origin" not in resp.headers


@pytest.mark.parametrize("origin", [
    "chrome-extension://abcdef", "http://localhost:3000", "http://127.0.0.1:9999", "http://[::1]:3000",
])
def test_pna_local_origins_get_allow_origin(pna_client, origin):
    resp = _preflight(pna_client, origin)
    assert resp.headers.get("access-control-allow-origin") == origin
    # PNA branch sets max-age 86400; the CORSMiddleware behind it sets 600.
    assert resp.headers.get("access-control-allow-private-network") == "true"
    assert resp.headers.get("access-control-max-age") == "86400"


# ── 6. OAuthCORSMiddleware ────────────────────────────────────────────────────

@pytest.fixture
def oauth_cors_app(monkeypatch, tmp_path, fake_sm):
    return _oauth_app(monkeypatch, tmp_path, fake_sm)


def _cors_client(app):
    return TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)


def _simple_cors(client, path, origin):
    return client.get(path, headers={"Origin": origin})


@pytest.mark.parametrize("path", ["/mcp", "/sse", "/health"])
def test_oauth_cors_evil_origin_gets_no_headers_on_data_routes(oauth_cors_app, path):
    resp = _simple_cors(_cors_client(oauth_cors_app), path, "https://evil.example")
    assert "access-control-allow-origin" not in resp.headers


@pytest.mark.parametrize("path,method", [
    ("/.well-known/oauth-authorization-server", "GET"),
    ("/register", "POST"),
    ("/token", "POST"),
])
def test_oauth_cors_evil_origin_gets_headers_on_public_routes(oauth_cors_app, path, method):
    client = _cors_client(oauth_cors_app)
    resp = client.options(path, headers={
        "Origin": "https://evil.example",
        "Access-Control-Request-Method": method,
    })
    assert resp.headers.get("access-control-allow-origin") == "*"


@pytest.mark.parametrize("origin", [
    "https://claude.ai", "https://chatgpt.com", "https://www.perplexity.ai",
])
def test_oauth_cors_connector_origins_on_mcp(oauth_cors_app, origin):
    resp = _simple_cors(_cors_client(oauth_cors_app), "/mcp", origin)
    assert resp.headers.get("access-control-allow-origin") == origin


@pytest.mark.parametrize("origin", ["https://claude.ai.evil.example", "http://claude.ai"])
def test_oauth_cors_lookalike_origins_refused(oauth_cors_app, origin):
    resp = _simple_cors(_cors_client(oauth_cors_app), "/mcp", origin)
    assert "access-control-allow-origin" not in resp.headers


def test_oauth_cors_extra_env_origin(monkeypatch, tmp_path, fake_sm):
    monkeypatch.setenv("MNEMO_CORS_ORIGINS", "https://extra.example")
    app = _oauth_app(monkeypatch, tmp_path, fake_sm)
    resp = _simple_cors(_cors_client(app), "/mcp", "https://extra.example")
    assert resp.headers.get("access-control-allow-origin") == "https://extra.example"
    resp = _simple_cors(_cors_client(app), "/mcp", "https://evil.example")
    assert "access-control-allow-origin" not in resp.headers


# ── 7. Proxying strips credentials ────────────────────────────────────────────

def test_without_token_params():
    assert without_token_params("token=a&api_key=b&keep=1&empty=&keep=2") == "keep=1&empty=&keep=2"
    assert without_token_params("token=a&api_key=b") == ""
    assert without_token_params("") == ""


def test_proxy_messages_strips_token_params(monkeypatch, tmp_path, fake_sm):
    app = _oauth_app(monkeypatch, tmp_path, fake_sm)
    captured = {}

    async def capture(request):
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"ok": True})

    with respx.mock:
        respx.post("http://localhost:8765/messages/").mock(side_effect=capture)
        client = _cors_client(app)
        resp = client.post(
            "/messages/?token=leaked1&api_key=leaked2&keep=1&other=two",
            headers={"Authorization": f"Bearer {TUNNEL}"}, json={},
        )
    assert resp.status_code == 200
    params = parse_qs(urlsplit(captured["url"]).query)
    assert params == {"keep": ["1"], "other": ["two"]}


def test_proxy_to_cm_strips_token_params(monkeypatch, tmp_path, fake_sm):
    app = _oauth_app(monkeypatch, tmp_path, fake_sm)
    captured = {}

    async def capture(request):
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"ok": True})

    with respx.mock:
        respx.get("http://localhost:3847/data").mock(side_effect=capture)
        client = _cors_client(app)
        resp = client.get(
            "/context-manager/data?token=leaked1&api_key=leaked2&keep=1",
            headers={"Authorization": f"Bearer {TUNNEL}"},
        )
    assert resp.status_code == 200
    params = parse_qs(urlsplit(captured["url"]).query)
    assert params == {"keep": ["1"]}


# ── 8. /mcp-config carries the link key, which then authenticates ─────────────

def test_sse_mcp_config_has_link_key_not_token_and_authenticates(monkeypatch):
    monkeypatch.setattr(sse_ad, "TOKEN", TOKEN)
    monkeypatch.setattr(tunnel_state, "get_tunnel_url", lambda: "https://xyz.example")
    monkeypatch.setenv("MNEMO_ALLOWED_HOSTS", "mem.example.com")
    observe = sse_ad.make_observe_app()
    with TestClient(observe, base_url=LOCAL, raise_server_exceptions=False) as c:
        data = c.get("/mcp-config").json()
    key = link_token(TOKEN)
    assert TOKEN not in data["local_url"] and TOKEN not in data["public_url"]
    assert f"token={key}" in data["local_url"]
    assert data["public_url"] == f"https://xyz.example/sse?token={key}"
    public_token = dict(parse_qsl(urlsplit(data["public_url"]).query))["token"]
    _fake_sse(monkeypatch)
    app = sse_ad.make_mcp_app()
    remote = TestClient(app, base_url=REMOTE, raise_server_exceptions=False)
    assert remote.get("/sse", params={"token": public_token}).status_code == 200
    assert remote.get("/sse", params={"token": TOKEN}).status_code == 401


def test_oauth_mcp_config_has_link_key_not_token_and_authenticates(monkeypatch, tmp_path, fake_sm):
    app = _oauth_app(monkeypatch, tmp_path, fake_sm)
    (tmp_path / "serveo_url").write_text("https://serveo.example")
    (tmp_path / "tunnel_token").write_text(TUNNEL)
    monkeypatch.setattr(oauth, "safe_ipc_call", AsyncMock(return_value={}))
    with TestClient(app, base_url=LOCAL, raise_server_exceptions=False) as c:
        data = c.get("/mcp-config").json()
    route = data["routes"]["/mcp/grok"]
    key = link_token(TUNNEL)
    assert TUNNEL not in route["fullurl"]
    assert route["fullurl"] == f"https://serveo.example/mcp/grok?api_key={key}"
    api_key = dict(parse_qsl(urlsplit(route["fullurl"]).query))["api_key"]
    with TestClient(app, base_url=REMOTE, raise_server_exceptions=False) as c:
        assert c.get("/mcp/grok", params={"api_key": api_key}).status_code == 200
        assert c.get("/mcp/grok", params={"api_key": TUNNEL}).status_code == 401
