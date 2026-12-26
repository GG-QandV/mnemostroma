# System Assessment — Mnemostroma v2.6.13

**Date:** 2026-12-26
**Source:** public runs of https://github.com/GG-QandV/mnemostroma-ci on the code of this release. The checks
of the automatic copy fail on v2.6.12.

| Check | Windows Server 2025 | Windows 11, ARM | macOS 15, Apple Silicon | macOS 15, Intel | Ubuntu 24.04 |
|---|---|---|---|---|---|
| Installation with the published files and commands | passed | passed | passed | passed | passed |
| Autostart registered, services run | passed | passed | passed | passed | passed |
| Write, search by meaning, 12 MCP tools | passed | passed | passed | passed | passed |
| Everything stops with `off`; notes kept after `on` | passed | passed | passed | passed | passed |
| A copy of the database is made after the start and is whole | passed | passed | passed | passed | passed |
| The last two copies are kept, the oldest is deleted, interval 24 hours | passed | passed | passed | passed | passed |
| Update from 2.6.12 | passed | not run | passed | not run | passed |
| Update from 2.6.11 | not run | not run | not run | not run | passed |
| Removal | passed | passed | passed | passed | not documented |

## Watch items

- An existing installation keeps its old interval until `mnemostroma db-dump-time 24` is run.
- The two copies take twice the size of the database, and a third is there for a moment while a new one is made.
- The copies are on the same disk as the database. They do not help if the disk fails.

## Not covered

A full day of waiting between two copies on a running system (covered by tests with a simulated clock),
Windows 10, start after a real reboot, the tray icon as a user sees it, tunnels and the browser extension on
Windows and macOS.
