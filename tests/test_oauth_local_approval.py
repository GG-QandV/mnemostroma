"""Approval by one button on the owner's computer, without the consent secret."""
import base64
import hashlib
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from mnemostroma.integration import mcp_oauth_adapter as adapter

LOCAL = "http://127.0.0.1:8769"
CHAT = "https://chatgpt.com/connector_platform_oauth_redirect"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
OWN = {"origin": LOCAL}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(adapter, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(adapter, "PUBLIC_URL", "https://memory.example")
    for store in ("_clients", "_codes", "_tokens", "_grants"):
        monkeypatch.setattr(adapter, store, {})
    return TestClient(adapter.make_app(tmp_path / "routes.json"), base_url=LOCAL, follow_redirects=False)


def _page(client, redirect=CHAT):
    """What a chat opens: (client_id, the public consent page)."""
    cid = client.post("/register", json={"redirect_uris": [redirect], "token_endpoint_auth_method": "none"}
                      ).json()["client_id"]
    return cid, client.get("/authorize", params={
        "client_id": cid, "redirect_uri": redirect, "response_type": "code",
        "code_challenge": CHALLENGE, "state": "s1"}).text


def _request_id(page):
    return re.search(r'name="request_id" value="([^"]+)"', page).group(1)


def test_one_button_signs_the_chat_in(client):
    cid, page = _page(client)
    link = re.search(r'href="([^"]+)"', page).group(1)
    assert link.startswith(f"{LOCAL}/authorize/local?")

    local = client.get(link)
    assert local.status_code == 200 and "Allow chatgpt.com" in local.text
    assert local.headers["x-frame-options"] == "DENY"
    assert adapter._codes == {}  # opening the page approves nothing

    done = client.post("/authorize/local", data={"request_id": _request_id(local.text)}, headers=OWN)
    answer = parse_qs(urlsplit(done.headers["location"]).query)
    assert done.headers["location"].startswith(CHAT + "?")
    assert answer["state"] == ["s1"] and answer["iss"] == ["https://memory.example"]
    issued = client.post("/token", data={"grant_type": "authorization_code", "client_id": cid,
                                         "code": answer["code"][0], "code_verifier": VERIFIER})
    assert issued.json()["access_token"]


def test_secret_never_appears_on_a_page(client):
    _, page = _page(client)
    local = client.get("/authorize/local", params={"request_id": _request_id(page)}).text
    assert adapter.get_consent_secret() not in page + local


@pytest.mark.parametrize("headers", [
    {"host": "memory.example"},
    {"x-forwarded-for": "203.0.113.5"},
    {"cf-connecting-ip": "203.0.113.5"},
])
def test_unreachable_through_the_tunnel(client, headers):
    request_id = _request_id(_page(client)[1])
    assert client.get("/authorize/local", params={"request_id": request_id}, headers=headers).status_code == 404
    assert client.post("/authorize/local", data={"request_id": request_id},
                       headers={**OWN, **headers}).status_code == 404
    assert adapter._codes == {}


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example", "https://memory.example",
                                    "http://127.0.0.1:9999", "chrome-extension://abc"])
def test_another_page_cannot_press_the_button(client, origin):
    request_id = _request_id(_page(client)[1])
    reply = client.post("/authorize/local", data={"request_id": request_id},
                        headers={"origin": origin} if origin else {})
    assert reply.status_code == 403
    assert adapter._codes == {}


@pytest.mark.parametrize("redirect", [
    "https://evil.example/cb", "https://chatgpt.com.evil.example/cb", "http://chatgpt.com/cb",
    "https://chatgpt.com@evil.example/cb", "https://evil.example/https://chatgpt.com", "myapp://chatgpt.com/cb",
])
def test_unknown_client_needs_the_secret(client, redirect):
    _, page = _page(client, redirect)
    assert "/authorize/local" not in page
    request_id = _request_id(page)
    assert client.get("/authorize/local", params={"request_id": request_id}).status_code == 400
    assert client.post("/authorize/local", data={"request_id": request_id}, headers=OWN).status_code == 400
    assert adapter._codes == {}


def test_a_request_is_approved_once_and_cannot_be_forged(client):
    data = {"request_id": _request_id(_page(client)[1])}
    assert client.post("/authorize/local", data=data, headers=OWN).status_code == 302
    assert client.post("/authorize/local", data=data, headers=OWN).status_code == 400
    forged = {"request_id": data["request_id"][:-1] + "x"}
    assert client.post("/authorize/local", data=forged, headers=OWN).status_code == 400
    assert len(adapter._codes) == 1
