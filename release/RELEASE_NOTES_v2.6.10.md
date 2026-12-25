# Release Notes — Mnemostroma v2.6.10

> **Date:** 2026-12-25

The automatic session summary works now. In v2.6.9 and earlier it was never created: the daemon
looked for a session name that did not exist, and the published build had no place to keep the result.

## Fixed

- After about five minutes without new messages the daemon writes a short summary of the last
  session: its brief, tags and key anchors. It is not a retelling of the whole conversation.
- Summaries are stored in the main database, one per session, and survive a restart. Credentials are
  masked. Deleting a session deletes its summary.

## Added

- `ctx_bridge` returns the newest summary as `last_session_summary`, so the next agent sees where the
  work stopped. The field is missing until the first summary exists.

## Update

Follow `UPGRADE.md`. The new table `session_summaries` is created at the first start; existing records
are not changed. If you come from v2.6.6 or earlier, read the notes of v2.6.8 first.

## Tests

The published build was run on Linux in a sandbox: the daemon created a summary by itself during an
idle period and returned it after a restart. The same scenario on v2.6.9 creates nothing.
Windows and macOS were not tested.
