# System Assessment — Mnemostroma v2.6.6

**Date:** 2026-12-02
**Source:** live snapshot of the running daemon (local `main`) plus a full test run on
`main` after the stale-test fix.

## Health Summary

| Indicator | Status | Notes |
|-----------|--------|-------|
| HTTP Read adapter (8762) | ✅ ok | `/health` → `{"status":"ok","adapter":"http_read","daemon":"connected"}` |
| Daemon RAM | ✅ ~99 MB | `pulse.json` `ram_mb` = 98.6, `ram_pct` = 9.4 |
| RAM index | ✅ 196 sessions | `status.json` `ram_index_count` = 196, `session_index_count` = 196 |
| Content index | ✅ 4 blocks | `content_index_count` = 4 |
| Pending writes | ✅ 0 | `pending_writes` = 0 |
| NER engine | ✅ gliner | `active_models.ner.engine` = `gliner`, 6 entity types |
| Watchdog | ✅ active | `mnemostroma-watchdog.service` = active |
| Tests | ✅ 1899 passed, 25 skipped, 1 xfailed | full run on `main`, green |

## Database

| DB | Size | Notes |
|----|------|-------|
| `~/.mnemostroma/mnemostroma.db` | 87 MB | sessions/anchors/precision + WAL |
| `~/.mnemostroma/logs.db` | 394 MB | telemetry, 30-day retention |

## Memory (RSS, snapshot)

| Process | RSS |
|---------|-----|
| mnemostroma daemon | ~99 MB |

## Watch items for testers

- **`logs.db` growth:** 394 MB at snapshot time, roughly double the v2.6.4 size (193 MB).
  Retention is 30 days; if the file keeps growing, check the retention job before the next
  release.
- **`ram_budget_mb`:** the key is now authoritative. Live deployment: 1050 MB peak budget,
  ~99 MB working daemon RSS (snapshot). Fresh installs without the key get the code
  default (750 MB).
- **OAuth on `/mcp`:** clients that used `/mcp` or `/mcp/chatgpt` without a token now get
  401. Register through OAuth or use `/sse`, `/messages/`, `/mcp/grok` with a Bearer token
  as before.
- **Extension tunneling flag:** `IS_MCP_TUNNELING_ENABLED` is `true` in the shipped
  extension, which keeps network capture active (`mcp_tunnel` mode) instead of `dom_only`.
  Kept deliberately: `dom_only` would silently reduce what the extension captures.

## Known Issues / Deferred

- The local virtualenv still reports the previously installed version until `pip install -U`
  is run; the release source is v2.6.6.
- The legacy `## Unreleased` block in `CHANGELOG.md` mixes older features and is written in
  Russian; it is scheduled for a separate docs cleanup.
- Log lines in `release/` history files of previous versions contain Russian text; only the
  v2.6.6 assets and the new `## 2.6.6` changelog section are guaranteed English.

## Verification commands

```bash
curl -s http://127.0.0.1:8762/health
curl -s http://127.0.0.1:8766/metrics | head
python3 -c "import json;print(json.load(open('$HOME/.mnemostroma/status.json')))"
```
