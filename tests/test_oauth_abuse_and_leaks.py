# SPDX-License-Identifier: FSL-1.1-MIT
"""OAuth adapter: nothing secret in logs or upstreams, no lock-out by strangers."""
import asyncio
import base64
import gzip
import hashlib
import json
import logging
import re

import httpx
import pytest
from starlette.testclient import TestClient

from mnemostroma.integration import mcp_oauth_adapter as oauth
from mnemostroma.integration.tunnel import token

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "verifier-" + "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(oauth, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(token, "TUNNEL_TOKEN_PATH", tmp_path / "tunnel_token")
    for name in ("_clients", "_codes", "_tokens", "_grants", "_failed_requests", "_spent_requests"):
        monkeypatch.setattr(oauth, name, {}, raising=False)


def _app(tmp_path, routes=None):
    path = tmp_path / "routes.json"
    if routes is not None:
        path.write_text(json.dumps({"routes": routes}))
    return oauth.make_app(routes_config_path=path)


@pytest.fixture
def client(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        yield c


def _register(c):
    r = c.post("/register", json={"redirect_uris": [REDIRECT]})
    assert r.status_code == 201
    return r.json()


def _open(c, client_id):
    page = c.get("/authorize", params={
        "client_id": client_id, "redirect_uri": REDIRECT,
        "response_type": "code", "code_challenge": CHALLENGE})
    assert page.status_code == 200
    return re.search(r'name="request_id" value="([^"]+)"', page.text).group(1)


def _confirm(c, request_id, secret=None):
    return c.post("/authorize/confirm", follow_redirects=False,
                  data={"request_id": request_id, "secret": secret or oauth.get_consent_secret()})


def _exchange(c, reg, redirect, **extra):
    code = re.search(r"code=([^&]+)", redirect.headers["location"]).group(1)
    return c.post("/token", data={"code": code, "code_verifier": VERIFIER,
                                  "client_id": reg["client_id"],
                                  "client_secret": reg.get("client_secret", ""), **extra})


# ── T-01 ──────────────────────────────────────────────────────────────────────

def test_debug_log_has_no_bodies_or_header_values(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(oauth.DebugMiddleware, "DEBUG", "1")
    caplog.set_level(logging.DEBUG, logger="mnemostroma")
    with TestClient(_app(tmp_path)) as c:
        reg = _register(c)
        consent = oauth.get_consent_secret()
        done = _confirm(c, _open(c, reg["client_id"]))
        access = _exchange(c, reg, done).json()["access_token"]
        c.get("/health", headers={"x-note": "header-value-marker"})
    log = caplog.text
    for secret in (consent, access, VERIFIER, reg["client_secret"], "header-value-marker"):
        assert secret not in log
    assert "x-note" in log and "'/token'" in log and "status=200" in log


def test_debug_mode_leaves_third_party_loggers_quiet(monkeypatch):
    seen = {}
    monkeypatch.setattr(logging, "basicConfig", lambda **kw: seen.update(kw))
    ours = logging.getLogger("mnemostroma")
    monkeypatch.setattr(ours, "level", ours.level)
    assert oauth._configure_logging("1") == "debug"
    ours.manager._clear_cache()
    assert seen["level"] == logging.INFO and ours.level == logging.DEBUG


def test_tool_error_text_is_not_logged(monkeypatch, caplog):
    async def boom(name, args):
        raise ValueError("memory-content-marker")

    monkeypatch.setattr(oauth, "safe_ipc_call", boom)
    from mcp.types import CallToolRequest, CallToolRequestParams
    srv = oauth._make_mcp_server()
    request = CallToolRequest(method="tools/call",
                              params=CallToolRequestParams(name="ctx_get", arguments={"session_id": "1"}))
    asyncio.run(srv.request_handlers[CallToolRequest](request))
    assert "call_tool 'ctx_get' failed: ValueError" in caplog.text
    assert "memory-content-marker" not in caplog.text


# ── T-09 ──────────────────────────────────────────────────────────────────────

def test_strangers_wrong_secrets_do_not_lock_the_owner_out(client):
    owner = _open(client, _register(client)["client_id"])
    stranger = _register(client)["client_id"]
    for _ in range(4):
        rid = _open(client, stranger)
        for _ in range(oauth.FAILURES_PER_REQUEST):
            assert _confirm(client, rid, "wrong").status_code in (400, 401)
    assert _confirm(client, owner).status_code == 302


def test_request_dies_after_a_few_wrong_secrets_and_is_single_use(client):
    reg = _register(client)
    rid = _open(client, reg["client_id"])
    codes = [_confirm(client, rid, "wrong").status_code for _ in range(oauth.FAILURES_PER_REQUEST)]
    assert codes == [401] * (oauth.FAILURES_PER_REQUEST - 1) + [400]
    assert _confirm(client, rid).status_code == 400

    rid = _open(client, reg["client_id"])
    assert _confirm(client, rid).status_code == 302
    assert _confirm(client, rid).status_code == 400


def test_forged_request_id_is_refused(client):
    rid = _open(client, _register(client)["client_id"])
    body, _, mac = rid.partition(".")
    entry = json.loads(base64.urlsafe_b64decode(body))
    entry["redirect_uri"] = "https://evil.example/cb"
    forged = base64.urlsafe_b64encode(json.dumps(entry).encode()).decode()
    assert _confirm(client, f"{forged}.{mac}").status_code == 400
    assert _confirm(client, "junk").status_code == 400


def test_flood_cannot_push_out_the_request_being_answered(client, monkeypatch):
    monkeypatch.setattr(oauth, "UNAPPROVED_CLIENT_LIMIT", 3)
    monkeypatch.setattr(oauth._register_limit, "limit", 1000)
    reg = _register(client)
    rid = _open(client, reg["client_id"])
    for _ in range(5):
        other = _register(client)["client_id"]
        for _ in range(30):
            _open(client, other)
    assert len(oauth._clients) == 3 and reg["client_id"] not in oauth._clients
    done = _confirm(client, rid)
    assert done.status_code == 302
    assert _exchange(client, reg, done).status_code == 200


def test_approved_client_survives_floods_and_ttl(client, monkeypatch):
    monkeypatch.setattr(oauth, "UNAPPROVED_CLIENT_LIMIT", 2)
    reg = _register(client)
    assert _confirm(client, _open(client, reg["client_id"])).status_code == 302
    for _ in range(4):
        stale = _register(client)["client_id"]
    assert reg["client_id"] in oauth._clients and len(oauth._clients) == 3
    monkeypatch.setattr(oauth, "UNAPPROVED_CLIENT_TTL_SEC", -1)
    newest = _register(client)["client_id"]
    assert stale not in oauth._clients and set(oauth._clients) == {reg["client_id"], newest}
    assert _open(client, reg["client_id"])


def test_wrong_client_secret_is_refused(client):
    reg = _register(client)
    done = _confirm(client, _open(client, reg["client_id"]))
    assert _exchange(client, reg, done, client_secret="nope-é").status_code == 401


def test_short_hand_made_consent_secret_keeps_a_global_limit(client, tmp_path):
    (tmp_path / "oauth_consent_secret").write_text("1234")
    oauth._secret_failures.events.clear()
    reg = _register(client)
    for _ in range(oauth._secret_failures.limit):
        _confirm(client, _open(client, reg["client_id"]), "0000")
    assert _confirm(client, _open(client, reg["client_id"]), "1234").status_code == 429
    oauth._secret_failures.events.clear()


# ── T-11 / T-12 ───────────────────────────────────────────────────────────────

def _upstream(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(oauth.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def _credentials():
    secret = token.get_or_create_tunnel_token()
    return {"authorization": f"Bearer {secret}", "api-key": secret,
            "cookie": f"t={secret}", "x-keep": "1"}


PROXY_ROUTES = {"/up": {"auth": ["bearer"], "transport": "proxy-mcp", "upstream": "http://up.invalid"}}


@pytest.mark.parametrize("path", ["/context-manager/x", "/up"])
def test_upstream_never_sees_our_credentials_and_reply_is_readable(tmp_path, monkeypatch, path):
    seen = {}

    def handler(request):
        seen.update(request.headers)
        return httpx.Response(200, content=gzip.compress(b'{"ok": true}'),
                              headers={"content-encoding": "gzip", "content-type": "application/json"})

    _upstream(monkeypatch, handler)
    with TestClient(_app(tmp_path, PROXY_ROUTES)) as c:
        r = c.post(path, headers=_credentials(), content=b"{}")
    assert r.json() == {"ok": True} and "content-encoding" not in r.headers
    assert seen["x-keep"] == "1"
    assert not {"authorization", "api-key", "cookie"} & set(seen)


@pytest.mark.parametrize("error,status", [(httpx.ConnectError, 502), (httpx.ReadTimeout, 504)])
def test_proxy_mcp_upstream_failure_hides_internals(tmp_path, monkeypatch, error, status):
    def handler(request):
        raise error("internal-detail", request=request)

    _upstream(monkeypatch, handler)
    with TestClient(_app(tmp_path, PROXY_ROUTES)) as c:
        r = c.post("/up", headers=_credentials(), content=b"{}")
    assert r.status_code == status and "internal-detail" not in r.text


def test_messages_proxy_error_hides_internals(client, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("internal-detail", request=request)

    _upstream(monkeypatch, handler)
    r = client.post("/messages/", headers=_credentials(), content=b"{}")
    assert r.status_code == 502 and "internal-detail" not in r.text


# ── T-20 ──────────────────────────────────────────────────────────────────────

def test_reload_updates_mcp_config_and_keeps_last_good(tmp_path):
    app = _app(tmp_path)
    path = tmp_path / "routes.json"
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1)) as c:
        reload = c.app.state.watcher._reload
        path.write_text(json.dumps({"routes": {"/new": {"auth": ["bearer"]}}}))
        asyncio.run(reload())
        config = c.app.state.route_config
        assert "/new" in config.routes
        for bad in ('[]', '{"routes": []}', '{"routes": {"/a": 1}}', '{"routes": {"/a": {"auth": [{}]}}}'):
            path.write_text(bad)
            asyncio.run(reload())
            assert c.app.state.route_config is config
        assert app.state.metrics.total_errors == 4
        assert "/new" in c.get("/mcp-config").json()["routes"]


@pytest.mark.parametrize("bad", ['[]', '{"routes": []}', '{"routes": {"/a": 1}}'])
def test_wrong_shape_is_a_named_config_error(tmp_path, bad):
    path = tmp_path / "routes.json"
    path.write_text(bad)
    with pytest.raises(ValueError, match="object"):
        oauth.load_route_config(path)


def test_null_watcher_section_is_accepted(tmp_path):
    path = tmp_path / "routes.json"
    path.write_text('{"watcher": null}')
    assert oauth.load_route_config(path).watcher.interval == 2.0
