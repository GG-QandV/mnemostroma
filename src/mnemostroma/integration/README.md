# Mnemostroma: Integration Layer

Adapters connecting Mnemostroma to external LLM agents and clients.

## Components
- `mcp_stdio_adapter.py`: MCP stdio transport — entry point for Claude Code and CLI agents.
- `mcp_sse_adapter.py`: MCP SSE transport — legacy, port 8765, embedded in the daemon. Auth via Bearer token.
- `mcp_http_adapter.py`: MCP Streamable HTTP for local clients (port 8768), embedded in the daemon.
- `mcp_oauth_adapter.py`: web chats through the tunnel (port 8769). OAuth sign-in, one address per chat.
- `tunnel/`: Serveo and Cloudflare tunnels.
- `mcp_server.py`: Legacy MCP server (kept for compatibility).
- `proxy.py`: API proxy middleware for transparent memory injection into LLM API calls.
- `sdk.py`: SDK helpers for agent integration.

## Architecture
All adapters connect to the daemon via IPC socket (`~/.mnemostroma/daemon.sock`).
The daemon (Conductor) is the single authority — adapters never import conductor directly.

## Data Flow
```
Agent      → mcp_stdio_adapter → IPC socket → Conductor → tools/*.py → RAM/SQLite
web chats  → mcp_oauth_adapter → IPC socket → Conductor → tools/*.py → RAM/SQLite
```

## Running
```bash
mnemostroma mcp   # stdio adapter (Claude Code)
mnemostroma tunnel start   # web chats
```
