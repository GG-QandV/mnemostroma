"""Health answers without a token say alive / not alive and nothing else."""
from unittest.mock import AsyncMock

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from mnemostroma.gateway import routes as gateway_routes
from mnemostroma.integration import (
    http_proxy,
    http_read_adapter,
    mcp_http_adapter,
    mcp_oauth_adapter,
    mcp_sse_adapter,
    proxy_passthrough,
)

SECRET = "/home/someone/.mnemostroma/daemon.sock exploded"
DOWN = {"status": "error", "daemon": "disconnected"}
LOCAL = "http://127.0.0.1"


def _sse_apps():
    conductor = AsyncMock()
    conductor.dispatch.side_effect = RuntimeError(SECRET)
    return mcp_sse_adapter.make_mcp_app(conductor), mcp_sse_adapter.make_observe_app(conductor)


@pytest.mark.parametrize("app", _sse_apps(), ids=["sse-mcp", "sse-observe"])
def test_sse_health_down_hides_error(app, caplog):
    r = TestClient(app, base_url=LOCAL).get("/health")

    assert (r.status_code, r.json()) == (503, DOWN)
    assert SECRET in caplog.text


@pytest.mark.parametrize("module, app", [
    (mcp_http_adapter, mcp_http_adapter.make_observe_app),
    (http_read_adapter, http_read_adapter.make_http_read_app),
], ids=["http", "http-read"])
def test_adapter_health(module, app, monkeypatch, caplog):
    client = TestClient(app(), base_url=LOCAL)
    monkeypatch.setattr(module, "safe_ipc_call", AsyncMock(return_value={}))
    up = client.get("/health").json()
    assert set(up) <= {"status", "daemon", "mcpConfirmed", "extension_version"} and up["status"] == "ok"

    monkeypatch.setattr(module, "safe_ipc_call", AsyncMock(side_effect=ConnectionError(SECRET)))
    down = client.get("/health")
    assert (down.status_code, down.json()) == (503, DOWN)
    assert SECRET in caplog.text


def test_proxy_health(monkeypatch, caplog):
    client = TestClient(Starlette(routes=[Route("/health", http_proxy.health)]))
    monkeypatch.setattr(http_proxy, "_pool", AsyncMock(call=AsyncMock(side_effect=OSError(SECRET))))

    r = client.get("/health")

    assert (r.status_code, r.json()) == (503, {"status": "error"})
    assert SECRET in caplog.text


def test_passthrough_and_gateway_health_are_bare():
    assert TestClient(proxy_passthrough.make_passthrough_app()).get("/health").json() == {"status": "ok"}
    app = Starlette(routes=[Route("/healthz", gateway_routes._healthz)])
    assert TestClient(app).get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize("headers, detailed", [
    ({}, False),
    ({"Authorization": "Bearer wrong"}, False),
    ({"Authorization": "Bearer tok"}, True),
])
def test_oauth_health_details_need_the_token(headers, detailed, monkeypatch):
    monkeypatch.setattr(mcp_oauth_adapter, "get_or_create_tunnel_token", lambda: "tok")
    app = Starlette(routes=[Route("/health", mcp_oauth_adapter.health)])

    data = TestClient(app).get("/health", headers=headers).json()

    assert (data["status"], data["mcpConfirmed"]) == ("ok", True)
    assert ({"routes", "reload"} <= set(data)) is detailed
    if not detailed:
        assert set(data) == {"status", "mcpConfirmed", "daemon"}
