# Release Notes — Mnemostroma v2.6.6

> **Date:** 2026-12-02

v2.6.6 is the first public release since v2.6.4. It bundles the reliability work that
landed as v2.6.5 (process identification, tunnel ownership, honest watchdog, real RAM
budget) with the security and agent-handoff work of v2.6.6: public MCP routes are
fail-closed, the HTTP read adapter requires auth, and `ctx_bridge` actually persists a
handoff instead of reporting success without storing anything.

One deliberate breaking change: clients that connected to `/mcp` or `/mcp/chatgpt`
without a token must now use OAuth.

## What's new

### Security: MCP routes are fail-closed

- `/mcp` and `/mcp/chatgpt` accept OAuth tokens only. A Bearer token or no token on those
  routes returns `401 {"error":"unauthorized"}`. `/sse` and `/messages/` still accept OAuth
  or Bearer; `/mcp/grok` keeps query-string Bearer tokens for Grok compatibility.
- Route policy is data (`DEFAULT_ROUTES`), and the connector specs in
  `docs/integration/connectors/` describe the target settings for Claude, ChatGPT and
  Perplexity.
- Tests: `tests/test_mcp_oauth_adapter.py`, `tests/test_mcp_oauth_adapter_spec.py`.

### Security: HTTP Read adapter requires auth

- The adapter on port 8762 is fail-closed: a missing or invalid key is rejected, and error
  responses no longer echo internal details.
- Tests: `tests/test_http_read_adapter.py`.

### Agent handoff: `ctx_bridge` writes for real

- `ctx_bridge` accepts handoff arguments and persists them: a JSONL handoff file plus a
  session brief indexed in RAM, HNSW and SQLite. Previously the call could report success
  while storing nothing, so a handoff silently disappeared.
- Spec: `SPEC-PF-bridge.md`; tests: `tests/test_ctx_bridge_handoff.py`.

### Watchdog verdict and heartbeat

- The daemon is restarted only after three consecutive stale checks, so one slow probe no
  longer kills a healthy process.
- Heartbeat writes are atomic, and the proxy is probed with a live HTTP request instead of a
  TCP connect — an open port is no longer reported as ok while the proxy is dead.
- Tests: `tests/test_watchdog_verdict.py`, `tests/test_heartbeat_atomic.py`.

### Process identification by argv tokens (v2.6.5)

- `core/proc_match.py` matches processes by exact `argv` tokens instead of substring search.
  A stop or kill can no longer land on the caller's own shell or an unrelated Python process.
- Used by `cli/commands.py` and `watchdog.py`.

### Tunnel process ownership (v2.6.5)

- A tunnel restart stops only the `cloudflared` it spawned. Ownership metadata lives in
  `integration/tunnel/state.py` and drives the tray; foreign tunnel processes survive.
- Smoke script: `scripts/smoke_tunnel_isolation.py`.

### RAM budget is the source of truth (v2.6.5)

- `ram_budget_mb` is now the value the runtime obeys (`conductor.py`,
  `memory/daemon_metrics.py`, `tools/admin.py`). Code default raised 650 → 750 MB after
  the 2026-09-24 incident where the watchdog killed a healthy daemon under memory
  pressure. The live deployment runs a 1050 MB peak budget; working set is ~100 MB
  daemon RSS.

### CLI

- `mnemostroma off` waits 30 s (was 5 s) after SIGTERM before SIGKILL, so an in-flight write
  can finish.
- The models manifest in `~/.mnemostroma` refreshes when the installed version changes, and
  `_check_environment_ready()` now actually runs from `on` and `run`.
- Tests: `tests/test_cli_off_grace.py`, `tests/test_cli_environment_guard.py`.

### Tray

- Provider URLs are shown while the tunnel is STALE, with current connection hints for
  Claude and Perplexity.
- Spawned children are reaped, so a discarded `Popen` handle no longer accumulates zombies.

### Gateway

- `x-opencode-session` is forwarded to opencode.ai upstreams, which reject requests without
  it; the conversation id keeps routing stable across turns.

### Clean shutdown

- `core/log_filters.py` suppresses `CancelledError` tracebacks emitted by adapters during a
  normal stop (HTTP read, MCP HTTP/SSE/OAuth).

### Docs

- `docs/integration/connectors/` — connector specs and provider guides (English for public,
  founder-personal notes kept in Repo A).
- `ALERT-SIGKILL.md`, `docs/ops/SIGKILL-ATTRIBUTION.md` — SIGKILL attribution runbook.
- README and `INSTALL.md` fully translated to English; anchors verified.

### Tests

- New: `test_ctx_bridge_handoff.py`, `test_watchdog_verdict.py`, `test_heartbeat_atomic.py`,
  `test_http_read_adapter.py`, `test_cli_off_grace.py`, `test_tunnel_process_ownership.py`,
  `test_proc_match.py`, `test_ram_budget.py`, `test_log_filters.py`,
  `test_cli_environment_guard.py`.
- Full run: **1843 passed, 44 skipped, 1 xfailed**.

## Upgrade notes

From v2.6.4 or v2.6.5:

```bash
pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.6"
systemctl --user restart mnemostroma-daemon
```

- If the NER bundle `gliner_small-v2.5` was never installed, run `mnemostroma install-models`
  once.
- No data migration. Existing sessions keep their vectors; chunked indexing applies to new
  sessions.
- `/mcp` clients must authenticate with OAuth. Bearer tokens remain valid on `/sse`,
  `/messages/` and `/mcp/grok`.

Rollback: reinstall the previous tag and restart the daemon.

## Stats

| Metric | Value |
| ------ | ----- |
| Tests | 1843 passed, 44 skipped, 1 xfailed |
| Breaking changes | 1 (public `/mcp` requires OAuth) |
| Daemon RSS (snapshot) | ~80 MB |
| RAM index | 196 sessions |

**v2.6.6** | Security, Agent Handoff & Process Ownership
