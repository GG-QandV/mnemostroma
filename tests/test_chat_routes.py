"""What the menus offer: one working address per chat."""
from mnemostroma.integration.mcp_oauth_adapter import DEFAULT_ROUTES
from mnemostroma.integration.tunnel.ui_meta import CHAT_UI_META, chat_routes


def _paths(routes):
    return {cfg["client"]: path for path, cfg in chat_routes(routes)}


def test_built_in_routes_give_one_address_per_chat():
    assert _paths(DEFAULT_ROUTES) == {
        "claude": "/mcp/claude", "chatgpt": "/mcp/chatgpt", "perplexity": "/mcp",
        "gemini": "/mcp/gemini", "grok": "/mcp/grok"}
    assert set(_paths(DEFAULT_ROUTES)) <= set(CHAT_UI_META)


def test_old_transport_is_offered_only_without_a_newer_one():
    sse = {"client": "claude", "transport": "sse"}
    http = {"client": "claude", "transport": "streamable-http"}
    assert _paths({"/sse": sse}) == {"claude": "/sse"}
    assert _paths({"/sse": sse, "/new": http}) == {"claude": "/new"}
    assert _paths({"/new": http, "/sse": sse}) == {"claude": "/new"}


def test_unknown_chats_come_last_and_need_no_transport():
    routes = {"/mine": {"client": "mine"}, "/g": {"client": "grok"}, "/x": {"auth": []}}
    assert [path for path, _ in chat_routes(routes)] == ["/g", "/mine"]
