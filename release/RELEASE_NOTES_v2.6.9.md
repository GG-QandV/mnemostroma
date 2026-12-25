# Release Notes — Mnemostroma v2.6.9

> **Date:** 2026-12-25

A small fix for v2.6.8. The code of the daemon, the tunnel and the extension is the same.

## Fixed

- `mnemostroma service install` works again after an installation with pip. In v2.6.8 it reported
  "Service installation failed" and exited with code 1, because the tunnel keepalive timer was
  missing from the package. The four core services were installed even then.

## Who should update

- If you installed v2.6.8 with pip and saw this message: update and run
  `mnemostroma service install` once more.
- If you update from v2.6.6 or earlier: go straight to v2.6.9 and follow `UPGRADE.md`. What is new
  since v2.6.6 is described in the notes of v2.6.8.
- If you use `scripts/update.sh` or a local clone, you were not affected.

## Tests

The command was run from the built package on Linux with a stand-in for systemd: it installs 7 unit
files and exits with code 0. A new test checks that every systemd template is part of the package.
