# System Assessment — Mnemostroma v2.6.12

**Date:** 2026-12-26
**Source:** public runs of https://github.com/GG-QandV/mnemostroma-ci on the code of this release. The same
checks fail on v2.6.11.

| Check | Windows Server 2025 | Windows 11, ARM | macOS 15, Apple Silicon | macOS 15, Intel | Ubuntu 24.04 |
|---|---|---|---|---|---|
| Installation with the published files and commands | passed | passed | passed | passed | passed |
| Autostart registered, services run | passed | passed | passed | passed | passed |
| Write, search by meaning, 12 MCP tools | passed | passed | passed | passed | passed |
| Everything stops with `off`; notes kept after `on` | passed | passed | passed | passed | passed |
| Installing again keeps the notes | passed | passed | passed | passed | passed |
| Update from 2.6.11 | passed | not run | passed | not run | passed |
| Search restored for notes saved by a broken 2.6.11 | no such notes: it did not start | — | passed | not run | passed |
| Removal | passed | passed | passed | passed | not documented |

## Watch items

- The first start needs about 340 MB of models from the network.
- On Windows the services run in console windows of the signed-in user. The installer prints a warning about
  `mnemostroma-service.exe`, which is not published; it is harmless.
- Intel Macs get the last `onnxruntime` and `cryptography` made for them. They receive no new versions.
- Libraries are limited only where a break is known. A new major version of another one can break a new
  installation again; the public checks show it.

## Not covered

Windows 10, start after a real reboot, the tray icon as a user sees it, tunnels and the browser extension on
Windows and macOS.
