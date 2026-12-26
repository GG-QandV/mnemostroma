# Mnemostroma Daemon Installation — macOS (launchd)

LaunchAgents for the Mnemostroma daemon, proxy and watchdog.

## Installation

Python 3.12, 3.13 or 3.14 is required (on Intel Macs 3.12 or 3.13).

```bash
bash scripts/macos/install.sh
```

This will:
1. Create `~/.mnemostroma/venv` and install Mnemostroma
2. Run `mnemostroma setup` (config, models, certificates)
3. Run `mnemostroma service install`: write `com.mnemostroma.{daemon,proxy,watchdog}.plist` to `~/Library/LaunchAgents/` and start them

With Mnemostroma already installed, `mnemostroma service install` is enough.

## Management

```bash
~/.mnemostroma/venv/bin/mnemostroma on
~/.mnemostroma/venv/bin/mnemostroma off
~/.mnemostroma/venv/bin/mnemostroma status

# Logs
tail -f ~/.mnemostroma/daemon.log
```

Remove the autostart: `mnemostroma off`, then delete `~/Library/LaunchAgents/com.mnemostroma.*.plist`.

## Details

- User-level agents, started at login
- Restarted after a crash, not after a clean stop
- Socket location: `~/.mnemostroma/daemon.sock`
