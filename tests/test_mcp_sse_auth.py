# SPDX-License-Identifier: FSL-1.1-MIT
import pytest
from starlette.testclient import TestClient
from mnemostroma.integration.mcp_sse_adapter import _check_auth, make_observe_app
from mnemostroma.integration.common import TOKEN, link_token

class MockRequest:
    def __init__(self, headers=None, query_params=None):
        self.headers = headers or {}
        self.query_params = query_params or {}

def test_check_auth_bearer_ok():
    req = MockRequest(headers={"Authorization": f"Bearer {TOKEN}"})
    assert _check_auth(req) is True

def test_check_auth_query_ok():
    req = MockRequest(headers={"host": "127.0.0.1"}, query_params={"token": TOKEN})
    assert _check_auth(req) is True

def test_check_auth_bearer_wrong():
    req = MockRequest(headers={"Authorization": "Bearer wrong-token"})
    assert _check_auth(req) is False

def test_check_auth_query_wrong():
    req = MockRequest(query_params={"token": "wrong-token"})
    assert _check_auth(req) is False

def test_check_auth_empty():
    req = MockRequest()
    assert _check_auth(req) is False

def test_mcp_config_no_serveo(monkeypatch):
    monkeypatch.setattr("mnemostroma.integration.tunnel.state.get_tunnel_url", lambda: None)
    app = make_observe_app()
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.get("/mcp-config")
    assert response.status_code == 200
    data = response.json()
    
    assert data["public_url"] is None
    assert f"token={link_token(TOKEN)}" in data["local_url"]
    assert TOKEN not in data["local_url"]
    assert "127.0.0.1:8765" in data["local_url"]

def test_mcp_config_with_serveo(monkeypatch):
    monkeypatch.setattr("mnemostroma.integration.tunnel.state.get_tunnel_url", lambda: "https://xyz.serveo.net")
    app = make_observe_app()
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.get("/mcp-config")
    assert response.status_code == 200
    data = response.json()
    
    assert data["public_url"] == f"https://xyz.serveo.net/sse?token={link_token(TOKEN)}"
    assert f"token={link_token(TOKEN)}" in data["local_url"]
