# System Assessment — Mnemostroma v2.6.11

**Date:** 2026-12-26
**Source:** memory was measured on v2.6.8 and not again. The other numbers are from live updates to builds
of the same day on one Linux machine; after them only the Serveo part of the tunnel changed.

| Indicator | Value |
|---|---|
| Daemon memory (RSS) | about 540 MB after a series of searches with the models loaded (v2.6.8) |
| Sessions / main database | 8,069 / 95 MB |
| Clean stop | 3–4 seconds |
| Break during an update, with backups | 16–24 seconds |
| Return of a dropped Serveo tunnel with a permanent name | 1 second, the same address (`ssh` started by hand) |
| MCP and API checks after the update | 174 of 174 |

## Watch items

- An idle Serveo tunnel gets a request every 25 minutes. That Serveo drops an address after about an hour
  without traffic is known from earlier use and was not repeated for this release.
- Serveo describes itself as a service for development and demonstrations, without guarantees.
- The extension depends on the pages of the chats: a redesign can break capture on one site. The popup
  then shows a warning.
- `IS_MCP_TUNNELING_ENABLED` stays `true` in the shipped extension, as before.

## Not covered

Windows, macOS, a real chat through Serveo, Claude, Gemini, Grok and Perplexity as connected chats,
capture on the live sites.
