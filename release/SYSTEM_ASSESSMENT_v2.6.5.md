# System Assessment — Mnemostroma v2.6.5

**Date:** 2026-12-02
**Source:** live snapshot of the running daemon (local `main`) plus a full test run at the
release commit `2983f60`.

## Health Summary

| Indicator | Status | Notes |
|-----------|--------|-------|
| HTTP Read adapter (8762) | ✅ ok | `/health` → `{"status":"ok","adapter":"http_read","daemon":"connected"}` |
| Daemon RAM | ✅ ~80 MB | `pulse.json` `ram_mb` = 79.9, `ram_pct` = 7.6 |
| RAM index | ✅ 196 sessions | `status.json` `ram_index_count` = 196, `session_index_count` = 196 |
| Content index | ✅ 4 blocks | `content_index_count` = 4 |
| Pending writes | ✅ 0 | `pending_writes` = 0 |
| NER engine | ✅ gliner | `active_models.ner.engine` = `gliner`, 6 entity types |
| Watchdog | ✅ active | `mnemostroma-watchdog.service` = active |
| Tests | ✅ 1843 passed, 44 skipped, 1 xfailed | full run at `2983f60`, green |

## Database

| DB | Size | Notes |
|----|------|-------|
| `~/.mnemostroma/mnemostroma.db` | 87 MB | sessions/anchors/precision + WAL |
| `~/.mnemostroma/logs.db` | 394 MB | telemetry, 30-day retention |

## Memory (RSS, snapshot)

| Process | RSS |
|---------|-----|
| mnemostroma daemon | ~80 MB |

## Watch items for testers

- **`logs.db` growth:** 394 MB at snapshot time, above the size seen at v2.6.4 (193 MB).
  Retention is 30 days; if the file keeps growing, check the retention job before the next
  release.
- **`ram_budget_mb`:** the key is now authoritative. Live deployment: 1050 MB peak budget,
  ~99 MB working daemon RSS. Fresh installs without the key get the code default (750 MB).
- **Tunnel ownership:** after upgrading, restart the tunnel once so the new state file is
  written; until then ownership metadata is absent and the tray shows no owner.
- **Extension tunneling flag:** `IS_MCP_TUNNELING_ENABLED` is `true` in the shipped extension,
  which keeps network capture active (`mcp_tunnel` mode) instead of `dom_only`.

## Known Issues / Deferred

- The local virtualenv still reports the previously installed version until `pip install -U`
  is run; the release source is v2.6.5.
- The legacy `## Unreleased` block in `CHANGELOG.md` mixes v2.6.4 features with v2.6.5 fixes
  and is written in Russian; it is scheduled for a separate docs cleanup.
- `tests/test_oauth_adapter_patched.py::test_perplexity_none_auth_route_still_open` asserts
  the pre-2.6.5 behavior of `/mcp` (open without auth). The route is fail-closed since the
  post-2.6.5 OAuth commit; the test is stale and does not affect the v2.6.5 tree.

## Verification commands

```bash
curl -s http://127.0.0.1:8762/health
curl -s http://127.0.0.1:8766/metrics | head
python3 -c "import json;print(json.load(open('$HOME/.mnemostroma/status.json')))"
```
