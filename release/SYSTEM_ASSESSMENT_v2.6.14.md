# System Assessment — Mnemostroma v2.6.14

**Date:** 2026-12-27
**Source:** the checks of https://github.com/GG-QandV/mnemostroma-ci, run locally in containers with systemd on
the code of this release.

## Linux

| Check | Ubuntu 24.04 | Fedora 45 | AlmaLinux 10 | AlmaLinux 9 |
|---|---|---|---|---|
| Installation with the published commands | passed | passed | passed | passed |
| Services run under systemd and are enabled | passed | passed | passed | passed |
| Write, search by meaning, 12 MCP tools | passed | passed | passed | passed |
| Everything stops with `off`; notes kept after `on` | passed | passed | passed | passed |
| A daily copy of the database is made, the last two are kept | passed | passed | passed | passed |
| Update from 2.6.13 | passed | passed | passed | not run |

Stopping the daemon at the moment it starts the tray icon: 30 seconds and killed before the fix, about 3
seconds and a clean stop after it (checked on Ubuntu 24.04).

## Windows and macOS

Not run for this version. The last full check was 2.6.13, see `SYSTEM_ASSESSMENT_v2.6.13.md`. The changes to the
program since then take effect only on Linux.

## Watch items

- Python 3.15 is not supported until `onnxruntime` publishes packages for it.
- GNOME shows the tray icon only with the extension `gnome-shell-extension-appindicator`.

## Not covered

Windows and macOS on this version, SELinux in enforcing mode, the tray icon on a Fedora desktop, RHEL and Rocky
Linux themselves, Windows 10, start after a real reboot.
