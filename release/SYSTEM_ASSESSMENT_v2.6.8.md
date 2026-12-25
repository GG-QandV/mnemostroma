# System Assessment — Mnemostroma v2.6.8

**Date:** 2026-12-25
**Source:** one Linux machine with about 8,000 stored sessions, plus the release test run.

| Indicator | Value |
|---|---|
| Daemon memory (RSS) | about 540 MB after a series of searches with the models loaded |
| Sessions in RAM / in the search index | 194 / 8,067 |
| Main database | 95 MB, of which about 8 MB is the new word index |
| Clean stop | 3 seconds |
| Restart with update | 28 seconds |
| Python tests | 3019 passed, 29 skipped |
| Extension tests | 322 passed |

## Watch items

- The first start after the update builds the word index. It took about a second here.
- The word search does not translate: a Russian query finds an English text only through the vectors.
- `IS_MCP_TUNNELING_ENABLED` stays `true` in the shipped extension, as in v2.6.6.

## Not covered

Windows, macOS, real Serveo and Cloudflare tunnels, live chat sites.
