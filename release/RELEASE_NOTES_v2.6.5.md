# Release Notes — Mnemostroma v2.6.5

> **Date:** 2026-12-02

v2.6.5 is a reliability release: the daemon, the watchdog and the tray now agree on which
process is which, a tunnel restart stops only the `cloudflared` it started, the watchdog
probes the proxy over HTTPS instead of an open port, and the RAM budget key is finally the
value the runtime obeys. No breaking changes, no config migration.

## What's new

### Process identification by argv tokens

- New `core/proc_match.py` matches Mnemostroma processes by exact `argv` tokens instead of
  substring search. Substring matching could hit the caller's own shell or an unrelated
  Python process with a similar command line, and then a stop or a kill landed on the wrong
  process. Both `cli/commands.py` and `watchdog.py` use the new matcher.
- Tests: `tests/test_proc_match.py` (88 lines) plus updated `test_status_integration.py`.

### Tunnel process ownership

- A tunnel restart no longer kills foreign `cloudflared` processes. `integration/tunnel/manager.py`
  records the PID it spawned, and `integration/tunnel/state.py` keeps the ownership metadata
  that the tray reads, so stop acts only on the owned process.
- New live smoke script `scripts/smoke_tunnel_isolation.py` and regression suite
  `tests/test_tunnel_process_ownership.py` (191 lines).

### Watchdog truthfulness

- The proxy check switched from a TCP connect to an HTTPS `/health` request. An open port
  is no longer reported as "ok" while the proxy is actually dead.
- Watchdog tests no longer shell out to `pgrep`: `iter_daemon_processes` is mocked.

### RAM budget is the source of truth

- `ram_budget_mb` was a dead key: it existed in config but the runtime used a different
  value. Now `conductor.py`, `memory/daemon_metrics.py` and `tools/admin.py` read the
  configured budget, and `config.py` exposes it.
- Code default raised **650 → 750 MB** after the 2026-09-24 incident where the watchdog killed a
  healthy daemon under memory pressure. The live deployment runs a 1050 MB peak budget
  with ~100 MB working daemon RSS. RCA:
  `docs/TODO+NewPhase/INVESTIGATION_ram_oom_watchdog_kill_2026-09-24.md`.
- Tests: `tests/test_ram_budget.py`.

### Clean shutdown

- New `core/log_filters.py` suppresses `CancelledError` tracebacks emitted by adapters during
  a normal stop. Applied to the HTTP read adapter and the MCP HTTP/SSE/OAuth adapters.
- Incident write-up: `docs/ops/2026-11-11-stability-fix.md`.

### Tray

- Spawned child processes are reaped, so a discarded `Popen` handle no longer accumulates
  zombies over a long session.

### CLI environment guard

- The models manifest in `~/.mnemostroma` is refreshed when the installed version changes,
  so a stale manifest no longer survives an upgrade.
- `_check_environment_ready()` existed but was never called; it now runs from `on` and `run`.
- Tests: `tests/test_cli_environment_guard.py`, `tests/test_restart_linux.py`.

### Gateway

- `x-opencode-session` is forwarded to opencode.ai upstreams, which reject requests without
  it. The conversation id keeps routing stable across turns.

### Docs and tests

- `docs/RESTART_WITH_NEW_NER.md` — restart procedure after the NER model switch.
- Four environment-dependent tests fixed, so the suite is green without local workarounds.

## Upgrade notes

```bash
pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.5"
systemctl --user restart mnemostroma-daemon
```

No config migration. If `ram_budget_mb` is absent from `config.json`, the effective budget is
now 750 MB (code default) instead of 650 MB. The live deployment sets an explicit
1050 MB. An explicit value in config still wins.

Rollback: reinstall the previous tag and restart the daemon; no data migration is involved.

## Stats

| Metric | Value |
| ------ | ----- |
| Tests | 1843 passed, 44 skipped, 1 xfailed |
| Breaking changes | 0 |
| Daemon RSS (snapshot) | ~80 MB |
| RAM index | 196 sessions |

**v2.6.5** | Reliability & Process Ownership
