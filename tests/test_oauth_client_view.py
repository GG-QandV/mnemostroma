"""The sign-in as a strict client (ChatGPT) checks it: every address and issuer must match exactly."""
import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from oauth_consent import authorize
from starlette.testclient import TestClient

from mnemostroma.integration import mcp_oauth_adapter as adapter

BASE = "https://memory.example"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
WELL_KNOWN = "/.well-known/oauth-"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(adapter, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(adapter, "PUBLIC_URL", BASE + "/")
    for store in ("_clients", "_codes", "_tokens", "_grants"):
        monkeypatch.setattr(adapter, store, {})
    with TestClient(adapter.make_app(tmp_path / "routes.json"), base_url="http://127.0.0.1:8769") as c:
        yield c


@pytest.mark.parametrize("path", ["/mcp", "/mcp/chatgpt", "/mcp/claude", "/mcp/gemini", "/mcp/grok"])
def test_whole_sign_in(client, path):
    resource = client.get(f"{WELL_KNOWN}protected-resource{path}").json()
    assert resource["resource"] == BASE + path
    assert resource["authorization_servers"] == [BASE]

    server = client.get(f"{WELL_KNOWN}authorization-server").json()
    assert server["issuer"] == BASE
    assert server["authorization_response_iss_parameter_supported"] is True
    assert set(resource["scopes_supported"]) <= set(server["scopes_supported"])

    registered = client.post("/register", json={"redirect_uris": [CALLBACK]}).json()
    verifier = "v" * 50
    done = authorize(client, {
        "client_id": registered["client_id"], "redirect_uri": CALLBACK, "response_type": "code",
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
        "code_challenge_method": "S256", "state": "s1", "resource": resource["resource"],
        "scope": "memory offline_access",
    })
    answer = parse_qs(urlsplit(done.headers["location"]).query)
    assert answer["iss"] == [server["issuer"]]
    assert answer["state"] == ["s1"]

    form = {"client_id": registered["client_id"], "client_secret": registered["client_secret"]}
    issued = client.post("/token", data={**form, "grant_type": "authorization_code", "code": answer["code"][0],
                                         "code_verifier": verifier, "redirect_uri": CALLBACK}).json()
    renewed = client.post("/token", data={**form, "grant_type": "refresh_token",
                                          "refresh_token": issued["refresh_token"]}).json()
    assert issued["scope"] == renewed["scope"] == "memory offline_access"

    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    reply = client.post(path, json=call, headers={"Authorization": f"Bearer {renewed['access_token']}"})
    assert reply.status_code == 200
    assert reply.json()["result"]["tools"]


@pytest.mark.parametrize("referer, goes_on", [
    (f"{BASE}/authorize?client_id=c&state=s", True),
    ("https://evil.example/authorize?client_id=c", False),
    (f"{BASE}.evil.example/authorize?client_id=c", False),
    (f"{BASE}/other?client_id=c", False),
    (f"{BASE}/authorize", False),
    (None, False),
])
def test_sign_in_survives_the_serveo_warning(client, referer, goes_on):
    """The warning page resubmits /authorize without its query."""
    reply = client.get("/authorize", headers={"referer": referer} if referer else {}, follow_redirects=False)
    if goes_on:
        assert (reply.status_code, reply.headers["location"]) == (302, referer)
    else:
        assert reply.status_code == 400


def test_a_request_with_parameters_is_never_replaced(client):
    reply = client.get("/authorize", params={"client_id": "mine"}, follow_redirects=False,
                       headers={"referer": f"{BASE}/authorize?client_id=other"})
    assert reply.status_code == 400
