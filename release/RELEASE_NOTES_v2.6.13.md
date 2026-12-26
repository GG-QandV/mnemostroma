# Release Notes — Mnemostroma v2.6.13

> **Date:** 2026-12-26

The daily copy of the database is made reliably, and old copies no longer fill the disk.

## What was wrong

- The timer of the automatic copy started again with every start of the daemon. On a computer that is
  switched off or restarted often, no copy was made for days, and nothing said so.
- Old copies were never deleted.

## Now

- One copy a day, counted by the clock from the last copy. If a copy is overdue, it is made about a minute
  after the start.
- The last two copies are kept. The new copy is verified first, only then the oldest one is deleted. If the
  new one is damaged, nothing is deleted.
- If the database has suddenly lost more than half of its sessions, the fullest older copy is kept.
- On Linux and macOS only your user can read a new copy.

The copies are in `~/.mnemostroma/backups`, named `mnemo_<date>_<time>.db`.

## Update

Follow `UPGRADE.md`. The database format does not change. Two things to know before you start:

- **Older automatic copies are deleted.** About a minute after the first start only the last two remain.
  Move a copy you want to keep to another directory first. Other files in the directory are not touched.
- **Your interval stays as it was**, 3 hours by default. Run this once, or the two copies cover only a few
  hours:

```bash
mnemostroma db-dump-time 24
```

## Tests

The published commands were run on temporary machines: Windows Server 2025, Windows 11 (ARM), macOS 15 on
Apple Silicon and Intel, Ubuntu 24.04. On each of them the daemon made a copy after the start, and with two old
copies present it made a new one and deleted the oldest. Updating from 2.6.12 was checked on Windows Server,
macOS on Apple Silicon and Ubuntu. The checks are public: https://github.com/GG-QandV/mnemostroma-ci

**Not tested:** a full day between two copies on a running system (only with a simulated clock), Windows 10,
start after a real reboot.
