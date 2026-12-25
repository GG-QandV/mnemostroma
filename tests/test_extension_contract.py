"""The browser extension and the :8766 observe app must agree on the wire shapes."""
import json
from unittest.mock import AsyncMock

from starlette.testclient import TestClient

from mnemostroma.integration.mcp_sse_adapter import make_observe_app
from mnemostroma.integration.tunnel import observe_handlers

LOCAL = {"base_url": "http://127.0.0.1:8766", "client": ("127.0.0.1", 50000)}


def test_observe_passes_prompt_and_answer_and_ignores_extra_fields():
    conductor = AsyncMock()
    text = "[user]\nquestion\n[assistant]\nanswer"
    payload = {
        "session_id": "browser-claude-abc-1", "exchangeId": "browser-claude-abc-1-1",
        "text": text, "isRegenerate": False, "capture_meta": {"provider": "claude"},
    }
    with TestClient(make_observe_app(conductor=conductor), **LOCAL) as client:
        assert client.post("/observe", json=payload).status_code == 200
    conductor.dispatch.assert_awaited_once_with(
        "observe", {"session_id": "browser-claude-abc-1", "text": text})


def test_tunnel_status_has_the_fields_the_popup_reads(monkeypatch):
    monkeypatch.setattr(observe_handlers, "get_tunnel_url", lambda: "https://t.example")
    monkeypatch.setattr(observe_handlers, "get_tunnel_token", lambda: None)
    with TestClient(make_observe_app(conductor=AsyncMock()), **LOCAL) as client:
        body = json.loads(client.get("/tunnel/status").content)
    assert body["running"] is True and body["url"] == "https://t.example"
    for chat in body["chats"]:
        assert {"label", "icon", "hint", "full_url", "needs_token", "token"} <= chat.keys()
