# Quick Start — Mnemostroma v2.6.6

## Security, Agent Handoff & Process Ownership

v2.6.6 is the first public release since v2.6.4. It bundles the reliability work of v2.6.5
(process identification, tunnel ownership, honest watchdog, real RAM budget) with new
security and agent-handoff work: public MCP routes are fail-closed, the HTTP read adapter
requires auth, and `ctx_bridge` actually persists a handoff.

### What's new in v2.6.6

- **Fail-closed `/mcp`**: `/mcp` and `/mcp/chatgpt` accept OAuth tokens only. A Bearer
  token or no token returns 401. `/sse` and `/messages/` still accept OAuth or Bearer;
  `/mcp/grok` keeps query-string Bearer tokens.
- **`ctx_bridge` writes**: the handoff (JSONL + session brief) is persisted and indexed;
  a call that used to report success without storing anything now stores data.
- **Watchdog verdict**: restart only after three consecutive stale checks; atomic heartbeat;
  proxy probed with a live HTTP request.
- **`mnemostroma off` grace 30 s** (was 5 s) before SIGKILL.
- **Tray**: provider URLs while STALE, current Claude/Perplexity hints, no zombie children.
- **Process matching**: `core/proc_match.py` matches argv tokens, not substrings.
- **RAM budget**: `ram_budget_mb` is authoritative — live deployment runs 1050 MB peak. Fresh installs without the key fall back to the code default (750 MB); working set is ~100 MB daemon RSS.
- **Clean shutdown**: `CancelledError` noise filtered out.

### Install / Upgrade

```bash
pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.6"
# or from a local clone:
# pip install -e ".[dev]"
```

Restart the full stack so every unit picks up the new version (a single daemon
restart would leave proxy, tunnel and tray on the old code, and the watchdog
— bound via `BindsTo=daemon` — would stay stopped):

```bash
systemctl --user stop mnemostroma-watchdog.service
systemctl --user stop mnemostroma-ui.service
systemctl --user stop mnemostroma-tunnel.service
systemctl --user stop mnemostroma-proxy.service
systemctl --user stop mnemostroma-daemon.service
mnemostroma off        # pidfile cleanup, no-op if already stopped
mnemostroma status     # must report stopped

systemctl --user start mnemostroma-daemon.service
sleep 3; curl -s http://127.0.0.1:8762/health
systemctl --user start mnemostroma-proxy.service mnemostroma-tunnel.service mnemostroma-ui.service
systemctl --user start mnemostroma-watchdog.service   # last: it reacts to a missing daemon
sleep 5 && mnemostroma status
```

- If the NER bundle `gliner_small-v2.5` was never installed, run
  `mnemostroma install-models` once.
- No data migration. Existing sessions keep their vectors; chunked indexing applies to
  new sessions.
- `/mcp` clients must authenticate with OAuth — see `docs/integration/connectors/`.

### Verify

```bash
# 1. Version
mnemostroma status             # Daemon: running, RAM: ... MB
python3 ~/.mnemostroma/venv/bin/pip show mnemostroma | grep Version

# 2. Daemon is up
curl -s http://127.0.0.1:8762/health

# 3. Watchdog is running
systemctl --user is-active mnemostroma-watchdog.service

# 4. Effective RAM budget
python3 -c "import json;print(json.load(open('$HOME/.mnemostroma/config.json')).get('ram_budget_mb','default 750'))"

# 5. RAM and index size
python3 -c "import json; d=json.load(open('$HOME/.mnemostroma/pulse.json')); print(d['ram_mb'],'MB /',d['sessions'],'sessions')"

# 6. Fail-closed check: no token on the OAuth adapter must be 401
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8769/mcp -H "Accept: application/json"
```
