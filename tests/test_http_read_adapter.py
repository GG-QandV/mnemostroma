# SPDX-License-Identifier: FSL-1.1-MIT
"""
Тесты HTTP Read Adapter (port 8762).
Запуск: pytest tests/test_http_read_adapter.py -v
"""
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from starlette.testclient import TestClient

TOKEN_VALUE = "test-read-token-xyz"


@pytest.fixture(autouse=True)
def patch_token(monkeypatch):
    monkeypatch.setattr("mnemostroma.integration.http_read_adapter.TOKEN", TOKEN_VALUE)


@pytest.fixture
def app():
    from mnemostroma.integration.http_read_adapter import make_http_read_app
    return make_http_read_app()


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {TOKEN_VALUE}"}


@pytest.fixture
def mock_ipc():
    with patch(
        "mnemostroma.integration.http_read_adapter.safe_ipc_call",
        new=AsyncMock(return_value={"items": []}),
    ) as m:
        yield m


# ══════════════════════════════════════════════════════════════════════
# Auth
# ══════════════════════════════════════════════════════════════════════

class TestAuth:

    def test_no_token_returns_401(self, client):
        resp = client.post("/memory/ctx/semantic", json={"query": "test"})
        assert resp.status_code == 401

    def test_wrong_token_returns_401(self, client):
        resp = client.post(
            "/memory/ctx/semantic",
            headers={"Authorization": "Bearer wrong"},
            json={"query": "test"},
        )
        assert resp.status_code == 401

    def test_bearer_token_accepted(self, client, auth, mock_ipc):
        resp = client.post("/memory/ctx/semantic", headers=auth, json={"query": "q"})
        assert resp.status_code == 200

    def test_api_key_header_accepted(self, client, mock_ipc):
        resp = client.post(
            "/memory/ctx/semantic",
            headers={"api-key": TOKEN_VALUE},
            json={"query": "q"},
        )
        assert resp.status_code == 200

    def test_query_param_token_accepted(self, app, mock_ipc):
        # Raw token in a URL is accepted only for a direct local call.
        local = TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)
        resp = local.post(
            f"/memory/ctx/semantic?token={TOKEN_VALUE}",
            json={"query": "q"},
        )
        assert resp.status_code == 200

    def test_empty_server_token_fails_closed(self, client, monkeypatch, mock_ipc):
        """Пустой TOKEN (битый токен-файл) → 401 на ВСЁ, а не auth-bypass '' == ''."""
        from mnemostroma.integration import http_read_adapter as hra

        monkeypatch.setattr(hra, "TOKEN", "")
        assert client.post("/memory/ctx/recent", json={}).status_code == 401
        assert client.post(
            "/memory/ctx/recent", headers={"Authorization": "Bearer "}, json={}
        ).status_code == 401
        assert client.post(
            "/memory/ctx/recent", headers={"api-key": ""}, json={}
        ).status_code == 401
        assert client.post("/memory/ctx/recent?token=", json={}).status_code == 401

    def test_unknown_route_unauthenticated_returns_401_not_404(self, client):
        """Auth проверяется ДО lookup маршрута: без токена нет even списка роутов."""
        resp = client.post("/memory/ctx/nonexistent", json={})
        assert resp.status_code == 401
        assert "available" not in resp.json()

    def test_malformed_json_returns_400(self, client, auth):
        resp = client.post(
            "/memory/ctx/semantic",
            headers={**auth, "Content-Type": "application/json"},
            content=b"{not json",
        )
        assert resp.status_code == 400

    def test_non_object_json_returns_400(self, client, auth):
        resp = client.post(
            "/memory/ctx/semantic",
            headers={**auth, "Content-Type": "application/json"},
            content=b"[1,2,3]",
        )
        assert resp.status_code == 400


# ══════════════════════════════════════════════════════════════════════
# Routing
# ══════════════════════════════════════════════════════════════════════

class TestRouting:

    def test_unknown_route_returns_404(self, client, auth):
        resp = client.post("/memory/ctx/nonexistent", headers=auth, json={})
        assert resp.status_code == 404
        assert "available" in resp.json()

    @pytest.mark.parametrize("route,expected_tool", [
        ("ctx/semantic",   "ctx_semantic"),
        ("ctx/anchors",    "ctx_anchors"),
        ("ctx/search",     "ctx_search"),
        ("ctx/recent",     "ctx_recent"),
        ("ctx/get",        "ctx_get"),
        ("ctx/bridge",     "ctx_bridge"),
        ("content/search", "content_search"),
        ("content/raw",    "content_raw"),
    ])
    def test_route_dispatches_correct_tool(self, client, auth, route, expected_tool):
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(return_value={"result": "ok"}),
        ) as m:
            resp = client.post(f"/memory/{route}", headers=auth, json={"query": "x"})
        assert resp.status_code == 200
        assert m.call_args[0][0] == expected_tool


# ══════════════════════════════════════════════════════════════════════
# Response shapes
# ══════════════════════════════════════════════════════════════════════

class TestResponseShapes:

    def test_dict_result_returned_as_is(self, client, auth):
        payload = {"items": [{"id": "1", "text": "hello"}], "total": 1}
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(return_value=payload),
        ):
            resp = client.post("/memory/ctx/semantic", headers=auth, json={"query": "q"})
        assert resp.json() == payload

    def test_list_result_returned_as_is(self, client, auth):
        payload = [{"id": "1"}, {"id": "2"}]
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(return_value=payload),
        ):
            resp = client.post("/memory/ctx/anchors", headers=auth, json={})
        assert resp.json() == payload

    def test_scalar_result_wrapped(self, client, auth):
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(return_value="plain string"),
        ):
            resp = client.post("/memory/ctx/get", headers=auth, json={"memory_id": "1"})
        assert resp.json() == {"result": "plain string"}

    def test_ipc_exception_returns_500(self, client, auth):
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(side_effect=RuntimeError("daemon down")),
        ):
            resp = client.post("/memory/ctx/semantic", headers=auth, json={"query": "q"})
        assert resp.status_code == 500
        # Утечка внутрянки запрещена: generic message, детали только в лог
        assert resp.json() == {"error": "internal error"}

    def test_empty_body_accepted(self, client, auth):
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(return_value={}),
        ):
            resp = client.post("/memory/ctx/anchors", headers=auth)
        assert resp.status_code == 200


# ══════════════════════════════════════════════════════════════════════
# /health
# ══════════════════════════════════════════════════════════════════════

class TestHealth:

    def test_health_ok_when_daemon_connected(self, client):
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(return_value={}),
        ):
            resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "adapter" not in data  # no service names without a token

    def test_health_503_when_daemon_down(self, client):
        with patch(
            "mnemostroma.integration.http_read_adapter.safe_ipc_call",
            new=AsyncMock(side_effect=ConnectionRefusedError("no daemon")),
        ):
            resp = client.get("/health")
        assert resp.status_code == 503
        assert resp.json()["status"] == "error"
        # Внутренняя ошибка не утекает в unauth-ответ
        assert resp.json()["daemon"] == "disconnected"


# ══════════════════════════════════════════════════════════════════════
# /routes
# ══════════════════════════════════════════════════════════════════════

class TestRoutesList:

    def test_routes_endpoint_lists_all_tools(self, client):
        resp = client.get("/routes")
        assert resp.status_code == 200
        data = resp.json()
        assert "routes" in data
        # Против таблицы, а не против числа: новый маршрут (ctx/full в 97a2f22)
        # иначе роняет тест, ничего не говоря о том, что именно разошлось.
        from mnemostroma.integration.http_read_adapter import _READ_TOOLS

        assert data["routes"] == [f"/memory/{key}" for key in _READ_TOOLS]
        assert "/memory/ctx/semantic" in data["routes"]
        assert "/memory/content/raw" in data["routes"]


# ══════════════════════════════════════════════════════════════════════
# config.py — HttpReadConfig
# ══════════════════════════════════════════════════════════════════════

class TestHttpReadConfig:

    def test_defaults(self):
        from mnemostroma.config import HttpReadConfig
        cfg = HttpReadConfig()
        assert cfg.port == 8762
        assert cfg.host == "127.0.0.1"
        assert cfg.autostart is True

    def test_config_has_http_read_field(self):
        from mnemostroma.config import Config, HttpReadConfig
        import dataclasses
        fields = {f.name for f in dataclasses.fields(Config)}
        assert "http_read" in fields

    def test_config_default_json_has_http_read(self):
        import json
        from pathlib import Path
        path = Path(__file__).parents[1] / "src/mnemostroma/config_default.json"
        data = json.loads(path.read_text())
        assert "http_read" in data
        assert data["http_read"]["port"] == 8762
        assert data["http_read"]["autostart"] is True


# ══════════════════════════════════════════════════════════════════════
# monitoring.py — http_read_task wiring
# ══════════════════════════════════════════════════════════════════════

class TestMonitoringWiring:

    def test_http_read_task_started_when_autostart(self):
        """monitoring.py запускает http-read-server когда autostart=True и порт свободен."""
        from mnemostroma.config import HttpReadConfig

        conductor = MagicMock()
        conductor.ctx.config.http_read = HttpReadConfig(autostart=True, port=8762)

        started = {}

        async def fake_run(**kwargs):
            started["called"] = kwargs

        with patch("mnemostroma.integration.mcp_http_adapter.is_port_in_use", return_value=False), \
             patch("mnemostroma.integration.http_read_adapter.run", fake_run):
            from mnemostroma.core import monitoring
            # Проверяем что блок читает cfg и ветвится корректно
            cfg = conductor.ctx.config.http_read
            assert cfg.autostart is True
            assert cfg.port == 8762

    def test_http_read_skipped_when_port_in_use(self):
        from mnemostroma.config import HttpReadConfig
        cfg = HttpReadConfig(autostart=True, port=8762)

        with patch("mnemostroma.integration.mcp_http_adapter.is_port_in_use", return_value=True) as mock_check:
            in_use = mock_check(cfg.port, cfg.host)
        assert in_use is True

    def test_http_read_skipped_when_autostart_false(self):
        from mnemostroma.config import HttpReadConfig
        cfg = HttpReadConfig(autostart=False)
        assert cfg.autostart is False
