# Release Notes — Mnemostroma v2.6.14

> **Date:** 2026-12-27

Mnemostroma can be installed on Fedora and the RHEL family with the documented commands, and on Linux the
daemon stops cleanly even right after its start.

## What was wrong

- The README promised Fedora but gave only commands for `apt`.
- The system Python of Fedora 45 (3.15) is too new and the one of RHEL 9 (3.9) is too old, so the installer
  stopped without saying what to do.
- Without git the installation failed with an error of `pip`.
- On any Linux with systemd: a daemon stopped about five seconds after its start, when it opens the tray icon,
  hung for 30 seconds and was killed. Notes not yet saved to the database could be lost.

## Now

On Fedora, RHEL, AlmaLinux and Rocky Linux (9 or 10) run this first:

```bash
sudo dnf install -y git-core python3.14
```

Then the usual command for Linux:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-daemon.sh)
```

If git or a supported Python is missing, the installer names the command that installs it. The hint about the
system libraries of the tray icon names the packages for `dnf` too.

The daemon no longer waits for the tray icon to start, so it stops in a few seconds at any moment.

## Update

Recommended on Linux: follow `UPGRADE.md`. On Windows and macOS the program works the same as in 2.6.13. The
database format does not change.

## Tests

The published commands were run on Ubuntu 24.04, Fedora 45, AlmaLinux 10 and AlmaLinux 9 in local containers
with systemd, with the scripts from https://github.com/GG-QandV/mnemostroma-ci. The hanging stop was reproduced
and no longer happens.

**Not tested:** Windows and macOS (the last full check there was 2.6.13), SELinux in enforcing mode,
the tray icon on a Fedora desktop, RHEL and Rocky Linux themselves (AlmaLinux is built to be compatible with
them), Windows 10, start after a real reboot.
