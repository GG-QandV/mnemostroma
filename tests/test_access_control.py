# SPDX-License-Identifier: FSL-1.1-MIT
"""F-01/F-02: nobody but the owner gets a token or the local config."""
import base64
import hashlib

import pytest
from starlette.testclient import TestClient

from mnemostroma.integration import mcp_http_adapter, mcp_sse_adapter
from mnemostroma.integration import mcp_oauth_adapter as oauth
from oauth_consent import authorize

REDIRECT = "https://client.example/cb"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def mnemo_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth, "_MNEMO_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def public():
    with TestClient(oauth.make_app(), base_url="https://mcp.example.org") as client:
        yield client


def _params(client):
    reg = client.post("/register", json={"redirect_uris": [REDIRECT]}).json()
    return {"client_id": reg["client_id"], "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": CHALLENGE, "state": "s&x=1"}


def test_authorize_issues_no_code_without_the_owner(public):
    r = public.get("/authorize", params=_params(public), follow_redirects=False)
    assert r.status_code == 200
    assert "location" not in r.headers
    assert not oauth._codes or all(c["redirect_uri"] != REDIRECT for c in oauth._codes.values())


def test_wrong_secret_issues_no_code(public):
    r = authorize(public, _params(public), secret="guess")
    assert r.status_code == 401
    assert "location" not in r.headers


def test_owner_secret_issues_a_code(public, mnemo_dir):
    r = authorize(public, _params(public))
    assert r.status_code == 302
    assert r.headers["location"].startswith(REDIRECT + "?code=")
    assert r.headers["location"].endswith("&state=s%26x%3D1")
    assert (mnemo_dir / "oauth_consent_secret").stat().st_mode & 0o777 == 0o600


LOCAL_ONLY = [("get", "/mcp-config"), ("get", "/tunnel/status"),
              ("post", "/tunnel/start"), ("post", "/tunnel/stop")]


@pytest.mark.parametrize("method,path", LOCAL_ONLY)
def test_public_requests_cannot_reach_local_endpoints(public, method, path):
    assert getattr(public, method)(path).status_code == 403


@pytest.mark.parametrize("header", [{"Cf-Connecting-Ip": "203.0.113.7"},
                                    {"X-Forwarded-For": "203.0.113.7"},
                                    {"Origin": "https://evil.example"}])
def test_proxied_or_web_requests_are_not_local(header):
    with TestClient(oauth.make_app(), base_url="http://127.0.0.1:8769") as client:
        assert client.get("/mcp-config", headers=header).status_code == 403
        assert client.get("/mcp-config").status_code == 200


OBSERVE_APPS = [mcp_sse_adapter.make_observe_app, mcp_http_adapter.make_observe_app]


@pytest.mark.parametrize("factory", OBSERVE_APPS)
@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "null"},
                                     {"Origin": "http://localhost:3000"},
                                     {"Host": "evil.example"}])
def test_observe_app_rejects_web_pages_and_rebinding(factory, headers):
    client = TestClient(factory(), base_url="http://127.0.0.1:8766")
    for method, path in [("get", "/mcp-config"), ("post", "/observe"), ("post", "/tunnel/stop"),
                         ("options", "/observe")]:
        if path == "/mcp-config" and factory is mcp_http_adapter.make_observe_app:
            continue
        r = getattr(client, method)(path, headers=headers)
        assert r.status_code == 403, (method, path)
        assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("factory", OBSERVE_APPS)
def test_observe_app_still_serves_the_extension_and_local_tools(factory):
    client = TestClient(factory(), base_url="http://127.0.0.1:8766")
    origin = "chrome-extension://abcdefghijklmnop"
    r = client.options("/observe", headers={"Origin": origin,
                                            "Access-Control-Request-Method": "POST"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == origin
    assert client.get("/tunnel/status").status_code == 200
