# Quick Start — Mnemostroma v2.6.5

## Reliability & Process Ownership

v2.6.5 makes the runtime honest about processes and memory: the daemon is identified by its
actual command line, a tunnel restart stops only the `cloudflared` it owns, the watchdog
checks the proxy over HTTPS instead of an open port, and the RAM budget in config is the
value the runtime obeys.

### What's new in v2.6.5

- **Process matching**: `core/proc_match.py` matches argv tokens, not substrings — stop and
  kill can no longer land on an unrelated Python process.
- **Tunnel ownership**: `cloudflared` started by Mnemostroma is tracked by PID and ownership
  state; foreign tunnel processes survive a restart.
- **Watchdog**: proxy health via HTTPS `/health`; an open port is no longer reported as ok.
- **RAM budget**: `ram_budget_mb` is the real budget now — live deployment runs 1050 MB peak. Code default 650 → 750 MB.
- **Clean shutdown**: `CancelledError` tracebacks during a normal stop are filtered out.
- **CLI**: models manifest refreshes on version change; the environment check actually runs.

### Install / Upgrade

```bash
pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.5"
# or from a local clone:
# pip install -e ".[dev]"
```

Restart the daemon so it picks up the new version:

```bash
systemctl --user restart mnemostroma-daemon
```

No config migration is required.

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
```
