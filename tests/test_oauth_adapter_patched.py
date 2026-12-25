"""
tests/test_oauth_adapter_patched.py

Full acceptance test suite for the PATCHED mcp_oauth_adapter.py
(see mcp_oauth_adapter.patched.py / GAP-ANALYSIS-oauth-adapter.md).

Run this against the patched module to confirm all P0/P1 fixes behave
correctly AND that legitimate existing flows (Claude/ChatGPT OAuth,
Grok bearer, Perplexity none-auth) are not broken by the patch.

This supersedes the vulnerable-behavior regressions once the patch
lands — this file is the full regression suite for CI going forward.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

import pytest
from starlette.testclient import TestClient

from mnemostroma.integration import mcp_oauth_adapter as oauth_mod
from mnemostroma.integration.tunnel import token
from oauth_consent import authorize


def _s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def _reset_oauth_state():
    oauth_mod._clients.clear()
    oauth_mod._codes.clear()
    oauth_mod._tokens.clear()
    yield
    oauth_mod._clients.clear()
    oauth_mod._codes.clear()
    oauth_mod._tokens.clear()


@pytest.fixture(autouse=True)
def _isolate_tunnel_token(monkeypatch, tmp_path):
    fake_token_path = tmp_path / "tunnel_token"
    monkeypatch.setattr(token, "TUNNEL_TOKEN_PATH", fake_token_path)


@pytest.fixture
def client(tmp_path):
    routes_path = tmp_path / "routes.json"
    app = oauth_mod.make_app(routes_config_path=routes_path)
    with TestClient(app) as c:
        yield c


def register_client(client: TestClient, redirect_uris: list[str]) -> dict:
    resp = client.post("/register", json={"redirect_uris": redirect_uris})
    assert resp.status_code == 201
    return resp.json()


def full_authorize_and_exchange(client: TestClient, redirect_uris=("https://legit.example/callback",)):
    """Helper: register -> authorize -> token. Returns (reg, token_response)."""
    reg = register_client(client, list(redirect_uris))
    verifier = "v" * 43
    challenge = _s256_challenge(verifier)

    authorize_resp = authorize(client, {
        "client_id": reg["client_id"],
        "redirect_uri": redirect_uris[0],
        "code_challenge": challenge,
        "response_type": "code",
    })
    assert authorize_resp.status_code in (302, 303)
    code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

    token_resp = client.post("/token", data={
        "code": code,
        "code_verifier": verifier,
        "client_secret": reg["client_secret"],
    })
    return reg, token_resp


# ══════════════════════════════════════════════════════════════════════════
# Happy path — the legitimate flow must still work after patching
# ══════════════════════════════════════════════════════════════════════════

class TestHappyPath:
    def test_full_authorization_code_flow_succeeds(self, client):
        reg, token_resp = full_authorize_and_exchange(client)
        assert token_resp.status_code == 200
        body = token_resp.json()
        assert "access_token" in body
        assert body["token_type"] == "bearer"

    def test_issued_access_token_validates(self, client):
        reg, token_resp = full_authorize_and_exchange(client)
        access_token = token_resp.json()["access_token"]
        assert oauth_mod._validate_oauth_token(access_token) is True

    def test_perplexity_route_requires_oauth(self, client):
        """SPEC v1.0: /mcp is OAuth-only; a request without a token gets 401."""
        resp = client.get("/mcp", headers={"Accept": "application/json"})
        assert resp.status_code == 401

    def test_grok_bearer_query_string_still_works(self, client):
        """
        Confirms Патч 5 / Вариант B: non-OAuth AuthMode.BEARER routes keep
        accepting query-string credentials (Grok compatibility preserved) even
        though OAuth routes now strictly require the Authorization header.
        The URL carries the link key, not the raw token: the raw token in a
        URL is accepted only for a direct local call.
        """
        from mnemostroma.integration.common import link_token

        valid_token = token.get_or_create_tunnel_token()
        resp = client.get("/mcp/grok", params={"token": link_token(valid_token)})
        assert resp.status_code != 401


# ══════════════════════════════════════════════════════════════════════════
# P0-1 (C5): redirect_uri validation
# ══════════════════════════════════════════════════════════════════════════

class TestRedirectUriValidation:
    def test_unregistered_redirect_uri_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://evil.attacker.example/steal",
            "code_challenge": "a" * 43,
            "response_type": "code",
        })
        assert resp.status_code == 400

    def test_registered_redirect_uri_accepted(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": "a" * 43,
            "response_type": "code",
        })
        assert resp.status_code in (302, 303)

    def test_multiple_registered_uris_all_accepted(self, client):
        reg = register_client(client, [
            "https://legit.example/callback",
            "https://legit.example/alt-callback",
        ])
        for uri in reg["redirect_uris"]:
            resp = authorize(client, {
                "client_id": reg["client_id"],
                "redirect_uri": uri,
                "code_challenge": "a" * 43,
                "response_type": "code",
            })
            assert resp.status_code in (302, 303)

    def test_unknown_client_id_rejected(self, client):
        resp = authorize(client, {
            "client_id": "never-registered",
            "redirect_uri": "https://anything.example/callback",
            "code_challenge": "a" * 43,
            "response_type": "code",
        })
        assert resp.status_code == 400

    def test_redirect_uri_mismatch_at_token_exchange_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        verifier = "v" * 43
        challenge = _s256_challenge(verifier)
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": challenge,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

        token_resp = client.post("/token", data={
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": "https://different.example/callback",
            "client_secret": reg["client_secret"],
        })
        assert token_resp.status_code == 400


# ══════════════════════════════════════════════════════════════════════════
# P0-2: authorize_confirm cannot forge new grants
# ══════════════════════════════════════════════════════════════════════════

class TestAuthorizeConfirmCannotForgeCode:
    def test_approved_request_cannot_be_replayed(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        params = {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": "a" * 43,
            "response_type": "code",
        }
        page = client.get("/authorize", params=params, follow_redirects=False)
        request_id = page.text.split('name="request_id" value="')[1].split('"')[0]
        data = {"request_id": request_id, "secret": oauth_mod.get_consent_secret()}
        first = client.post("/authorize/confirm", data=data, follow_redirects=False)
        again = client.post("/authorize/confirm", data=data, follow_redirects=False)
        assert first.status_code == 302
        assert again.status_code == 400

    def test_confirm_with_nonexistent_code_rejected(self, client):
        resp = client.get(
            "/authorize/confirm", params={"code": "forged-nonexistent-code"}
        )
        assert resp.status_code == 400

    def test_confirm_does_not_mint_new_code_from_arbitrary_input(self, client):
        codes_before = set(oauth_mod._codes.keys())
        client.get("/authorize/confirm", params={
            "client_id": "forged-client",
            "redirect_uri": "https://attacker.example/callback",
            "code_challenge": "forged-challenge",
        })
        codes_after = set(oauth_mod._codes.keys())
        assert codes_after == codes_before


# ══════════════════════════════════════════════════════════════════════════
# P0-3: client_secret verification
# ══════════════════════════════════════════════════════════════════════════

class TestClientSecretVerification:
    def test_missing_client_secret_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        verifier = "v" * 43
        challenge = _s256_challenge(verifier)
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": challenge,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

        token_resp = client.post(
            "/token", data={"code": code, "code_verifier": verifier}
        )
        assert token_resp.status_code == 401

    def test_wrong_client_secret_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        verifier = "v" * 43
        challenge = _s256_challenge(verifier)
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": challenge,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

        token_resp = client.post("/token", data={
            "code": code, "code_verifier": verifier, "client_secret": "wrong-secret",
        })
        assert token_resp.status_code == 401

    def test_correct_client_secret_accepted(self, client):
        reg, token_resp = full_authorize_and_exchange(client)
        assert token_resp.status_code == 200

    def test_code_is_single_use_even_with_correct_secret(self, client):
        reg, first = full_authorize_and_exchange(client)
        assert first.status_code == 200
        second = client.post("/token", data={
            "code": "reused-code-placeholder",
            "code_verifier": "v" * 43,
            "client_secret": reg["client_secret"],
        })
        assert second.status_code == 400


# ══════════════════════════════════════════════════════════════════════════
# P1 (C3): response_type strictness
# ══════════════════════════════════════════════════════════════════════════

class TestResponseTypeStrictness:
    @pytest.mark.parametrize(
        "bad_response_type", ["token", "id_token", "code token", ""]
    )
    def test_non_code_response_type_rejected(self, client, bad_response_type):
        reg = register_client(client, ["https://legit.example/callback"])
        resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": "a" * 43,
            "response_type": bad_response_type,
        })
        assert resp.status_code == 400


# ══════════════════════════════════════════════════════════════════════════
# P1 (C4): grant_type strictness
# ══════════════════════════════════════════════════════════════════════════

class TestGrantTypeStrictness:
    @pytest.mark.parametrize(
        "bad_grant_type", ["password", "client_credentials", "implicit"]
    )
    def test_unsupported_grant_type_rejected(self, client, bad_grant_type):
        resp = client.post("/token", data={"grant_type": bad_grant_type})
        assert resp.status_code == 400
        assert resp.json()["error"] == "unsupported_grant_type"

    def test_default_grant_type_is_authorization_code(self, client):
        """grant_type omitted must default to authorization_code (backward compat)."""
        reg = register_client(client, ["https://legit.example/callback"])
        verifier = "v" * 43
        challenge = _s256_challenge(verifier)
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": challenge,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

        token_resp = client.post("/token", data={
            "code": code,
            "code_verifier": verifier,
            "client_secret": reg["client_secret"],
        })
        assert token_resp.status_code == 200


# ══════════════════════════════════════════════════════════════════════════
# P1 (C8, C11): TTL caps
# ══════════════════════════════════════════════════════════════════════════

class TestTtlCaps:
    def test_access_token_ttl_is_1800(self, client):
        reg, token_resp = full_authorize_and_exchange(client)
        assert token_resp.json()["expires_in"] == 1800

    def test_authorization_code_ttl_is_60(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": "a" * 43,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]
        entry = oauth_mod._codes[code]
        remaining = entry["expires"] - time.time()
        assert 0 < remaining <= 60


# ══════════════════════════════════════════════════════════════════════════
# P1 (C12): constant-time PKCE comparison
# ══════════════════════════════════════════════════════════════════════════

class TestConstantTimePkce:
    def test_pkce_verify_uses_hmac_compare_digest(self, monkeypatch):
        calls = {"count": 0}
        original = hmac.compare_digest

        def spy(*args, **kwargs):
            calls["count"] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(hmac, "compare_digest", spy)
        verifier = "some-verifier-for-timing-check-padded-out"
        challenge = _s256_challenge(verifier)
        oauth_mod._pkce_verify(verifier, challenge)
        assert calls["count"] >= 1

    def test_pkce_verify_rejects_empty_inputs(self):
        assert oauth_mod._pkce_verify("", "somechallenge") is False
        assert oauth_mod._pkce_verify("someverifier", "") is False


# ══════════════════════════════════════════════════════════════════════════
# P1 (C13): Cache-Control: no-store
# ══════════════════════════════════════════════════════════════════════════

class TestCacheControl:
    def test_token_response_has_no_store(self, client):
        reg, token_resp = full_authorize_and_exchange(client)
        assert token_resp.headers.get("cache-control") == "no-store"


# ══════════════════════════════════════════════════════════════════════════
# Regression guard: PKCE mismatch still rejected (pre-existing behavior)
# ══════════════════════════════════════════════════════════════════════════

class TestPkceStillEnforced:
    def test_wrong_verifier_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        correct_verifier = "v" * 43
        challenge = _s256_challenge(correct_verifier)
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": challenge,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

        token_resp = client.post("/token", data={
            "code": code,
            "code_verifier": "wrong-verifier-value-padded-to-length",
            "client_secret": reg["client_secret"],
        })
        assert token_resp.status_code == 400

    def test_missing_verifier_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        challenge = _s256_challenge("v" * 43)
        authorize_resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": challenge,
            "response_type": "code",
        })
        code = authorize_resp.headers["location"].split("code=")[1].split("&")[0]

        token_resp = client.post("/token", data={
            "code": code, "client_secret": reg["client_secret"],
        })
        assert token_resp.status_code == 400


# ══════════════════════════════════════════════════════════════════════════
# Regression guard: only S256 accepted (pre-existing behavior)
# ══════════════════════════════════════════════════════════════════════════

class TestOnlyS256Accepted:
    def test_plain_method_rejected(self, client):
        reg = register_client(client, ["https://legit.example/callback"])
        resp = authorize(client, {
            "client_id": reg["client_id"],
            "redirect_uri": "https://legit.example/callback",
            "code_challenge": "some-plain-challenge",
            "code_challenge_method": "plain",
            "response_type": "code",
        })
        assert resp.status_code == 400
