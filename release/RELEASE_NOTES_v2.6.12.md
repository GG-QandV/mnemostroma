# Release Notes — Mnemostroma v2.6.12

> **Date:** 2026-12-26

Installation works again. If you installed Mnemostroma since 15 December 2026, or use Windows or macOS,
please update.

## All systems

- **Search by meaning failed in new installations.** They got `tokenizers` 1.0, which Mnemostroma does
  not support. Its version is now limited. Older installations were not affected.
- Python 3.12, 3.13 and 3.14 are supported. On 3.15 the installation stops with a clear message.
- The `pip` and `pipx` commands in the README are corrected.
- Linux: the installer from the README now starts the daemon. Before, a new installation had no configuration.
- `mnemostroma on` right after a stop no longer says "already running" about a daemon that is ending.

## Windows

- The installer finds a supported Python and no longer says "Done" after a failure.
- The daemon, the proxy and the watchdog start, and start again at login.
- `mnemostroma off` lets the daemon save its queue before it stops. The uninstaller does the same.

## macOS

- `mnemostroma service install` registers the autostart. Before, the daemon did not start at login.
- Intel Macs are supported with Python 3.12 or 3.13.

## Update

Follow `UPGRADE.md`. The database format does not change.

**If you installed Mnemostroma on Linux or macOS since 15 December 2026**, run one more command after the
update. The notes are safe, but they were saved without the data for search by meaning:

```bash
mnemostroma off
~/.mnemostroma/venv/bin/python3 -m mnemostroma.tools.reembed
mnemostroma on
```

## Tests

The commands of the README and the installers were run as published on temporary machines: Windows Server
2025, Windows 11 (ARM), macOS 15 on Apple Silicon and Intel, Ubuntu 24.04. Checked: installation, autostart
registration, the tray process, writing, search, MCP, stop and start, updating from 2.6.11 (Windows Server,
macOS on Apple Silicon, Ubuntu), removal on Windows and macOS. The checks are public:
https://github.com/GG-QandV/mnemostroma-ci

**Not tested:** Windows 10, start after a real reboot, the tray icon as a user sees it, tunnels and the
browser extension on Windows and macOS.
