# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio

import httpx
from mcp.server.session import ServerSession
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from mnemostroma.integration import mcp_oauth_adapter

# ── No list_changed after `initialized`: a stateless request has nobody to send it to ──

def test_initialized_sends_no_list_changed(monkeypatch):
    """The transport of the request is closed by then: each try only logged a warning."""
    sent = []

    async def spy(self):
        sent.append(self)

    monkeypatch.setattr(ServerSession, "send_tool_list_changed", spy)

    async def run():
        sm = StreamableHTTPSessionManager(
            app=mcp_oauth_adapter._make_mcp_server(), json_response=True, stateless=True
        )
        headers = {"accept": "application/json, text/event-stream"}
        async with sm.run(), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=sm.handle_request), base_url="http://test"
        ) as client:
            reply = await client.post("/", headers=headers, json={
                "jsonrpc": "2.0", "method": "notifications/initialized"})
            assert reply.status_code == 202
            await asyncio.sleep(0.4)
            reply = await client.post("/", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            return reply.json()["result"]["tools"]

    assert len(asyncio.run(run())) == len(mcp_oauth_adapter._TOOLS)
    assert sent == []
