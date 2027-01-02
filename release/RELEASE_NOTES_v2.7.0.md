# Release Notes — Mnemostroma v2.7.0

> **Date:** 2027-01-02

Conversations of opencode and Claude Code are recorded, full texts are kept for good, the search finds older notes, and the
daemon takes about half the memory.

## Memory of your conversations

- **opencode** is recorded from the history of its local server: your messages, the answers and the results of tools, without
  the content of files. On by default.
- **Claude Code**, its desktop app included, is recorded through the local proxy after `mnemostroma claude on` (tested on
  Linux). If the proxy is down, a small service keeps Claude Code connected and nothing is recorded.
- **Full texts stay.** They used to be erased after 30 days without use, even those of principles. On a copy of a real memory
  the search put the right note in the first five in 94% of cases with the texts and in 49% without them. Texts erased before
  do not come back, and the database grows faster.
- **Older notes are found.** Fresh notes no longer push out the right ones: 94% in the first five instead of 68%.
- `ctx_semantic` and `ctx_recent` take dates, for questions like "what did we decide last week".
- A principle is made only of your own words, not of what an agent has read.

## A lighter daemon

| Linux, a working daemon | Before | Now |
|---|---|---|
| Peak memory in the first minutes | 1402 MB | 766 MB |
| One message, average of the analysis | 4.9 s | 1.8 s |

The average rests on few messages (30 and 5) of different length. The smaller tokenizer and the lower load on the processor
work on every system, the quick return of memory only on Linux.

## Update

Follow `UPGRADE.md`. Worth knowing:

- Nothing listens on port 8764 any more. Remove a global `HTTPS_PROXY=http://127.0.0.1:8764`, or programs lose the network.
- Run `mnemostroma setup` and `mnemostroma service install` once.
- There is a new dependency, `sentencepiece`.

## Tests

The full test suite (3097 tests) and a clean installation passed on Linux. On Windows Server 2025, Windows 11 (ARM) and
macOS (Apple Silicon and Intel) the installation, writing, search, restart and update passed.

On Windows the removal left the task "Mnemostroma Direct" in the Task Scheduler. This was fixed on 2027-01-02; the scripts
are always downloaded in their current version.

**Not tested:** a clean installation on Apple Silicon (the update from 2.6.13 passed there), Windows 10, memory use on
Windows and macOS, start after a real reboot.
