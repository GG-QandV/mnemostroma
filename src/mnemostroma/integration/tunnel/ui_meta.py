# tunnel/ui_meta.py — UI-метаданные чатов.
# Единственный источник правды. Импортируется в tray.py и observe_handlers.py.
# Добавить новый чат: только сюда + новая запись в routes.json.

from typing import TypedDict


class ChatMeta(TypedDict):
    label:       str
    icon:        str
    hint:        str
    needs_token: bool  # True = also offer the static token: the client may not sign in


CHAT_UI_META: dict[str, ChatMeta] = {
    "claude": {
        "label":       "Claude.ai",
        "icon":        "🤖",
        "hint":        "Customize → Connectors → Add → Custom → Web; sign in when asked",
        "needs_token": False,
    },
    "chatgpt": {
        "label":       "ChatGPT",
        "icon":        "💬",
        "hint":        "chatgpt.com/plugins → + → Add custom MCP server; Authentication: OAuth",
        "needs_token": False,
    },
    "perplexity": {
        "label":       "Perplexity",
        "icon":        "🔍",
        "hint":        "Plugins → Add custom → Add MCP connector → Remote; OAuth (empty fields), Streamable HTTP",
        "needs_token": False,
    },
    "gemini": {
        "label":       "Gemini",
        "icon":        "✨",
        "hint":        "Connected apps → custom app; needs an English interface and History on",
        "needs_token": False,
    },
    "grok": {
        "label":       "Grok",
        "icon":        "⚡",
        "hint":        "grok.com/connectors → New Connector → Custom; sign in, or use the token if asked",
        "needs_token": True,
    },
    "cm": {
        "label":       "Context Memory",
        "icon":        "🧠",
        "hint":        "Settings → Custom connector → Streamable HTTP",
        "needs_token": False,
    },
}

# Fallback для неизвестных клиентов из routes.json
_GENERIC_META: ChatMeta = {
    "label":       "",   # заполняется через client.capitalize() на месте вызова
    "icon":        "🔗",
    "hint":        "Paste URL in MCP settings",
    "needs_token": False,
}


def get_meta(client: str) -> ChatMeta:
    """Возвращает метаданные клиента. Для unknown client — generic fallback."""
    if client in CHAT_UI_META:
        return CHAT_UI_META[client]
    return {**_GENERIC_META, "label": client.capitalize()}


def chat_routes(routes: dict[str, dict]) -> list[tuple[str, dict]]:
    """One address per chat, for menus: the newest transport, without internal routes."""
    best: dict[str, tuple[str, dict]] = {}
    for path, cfg in routes.items():
        client, transport = cfg.get("client", ""), cfg.get("transport")
        if client in ("", "internal") or transport == "sse-messages":
            continue
        if client not in best or (best[client][1].get("transport") == "sse" and transport != "sse"):
            best[client] = (path, cfg)
    order = list(CHAT_UI_META)
    return sorted(best.values(), key=lambda item: (
        order.index(item[1]["client"]) if item[1]["client"] in order else len(order)))
