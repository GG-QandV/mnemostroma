# Release Notes — Mnemostroma v2.6.8

> **Date:** 2026-12-25

v2.6.8 is a security and reliability release. It closes the findings of a full audit of the
daemon, the tunnel, the command line, the installer and the browser extension. Updating is
recommended for everyone, and strongly for anyone who runs the tunnel. Version 2.6.7 was not
published.

## Security

- **Owner consent for OAuth.** `/authorize` shows a consent page. A code is issued only after you
  enter the secret from `~/.mnemostroma/oauth_consent_secret`. Changing the secret withdraws all
  approvals.
- **No secrets in logs.** Earlier versions could write tokens and memory content to
  `~/.mnemostroma/adapter.log` while the tunnel was running. Delete that file and rotate your tokens.
- **Keys in links.** A link carries a key derived from the token. The token itself is accepted in a
  URL only for direct local calls.
- **Host check and scoped CORS.** The SSE and HTTP adapters answer only to local names, IP
  addresses, your own tunnel and the hosts in `MNEMO_ALLOWED_HOSTS`.
- **Credentials are masked** before text is stored in memory or logs. Older records can be masked
  with `python -m mnemostroma.tools.mask_history`.
- **Processes of other programs are left alone.** Stop, restart and cleanup match the exact process
  and home directory.

## Memory and search

- **Search by words** works next to the vector search and covers the whole memory, not only the
  sessions in RAM. Measured on a copy of a real, mostly Russian memory:

  | Query | Right session in the top 5, before | v2.6.8 |
  |---|---|---|
  | Four words of a session | 19 of 90 | 75 of 90 |
  | A phrase of a session | 62 of 90 | 77 of 90 |

  "Before" is the previous development build, not v2.6.6.
- Late writes are saved on shutdown; counters and corrected values are no longer lost; changing the
  embedding model no longer erases vectors. `python -m mnemostroma.tools.reembed` rebuilds them.

## Daemon, command line, tunnel

- One daemon and one tunnel per user. A second `mnemostroma run` refuses to start instead of
  killing the working daemon.
- A failed start exits with an error, so systemd restarts it.
- `--help` never runs a command, unknown arguments are errors, and `config set` refuses a config the
  daemon cannot load.
- `mnemostroma tunnel stop` really stops the tunnel. New: `tunnel restart`,
  `tunnel start --subdomain NAME`.
- `scripts/update.sh` backs up both databases first, stops on the first error and never opens the
  tunnel by itself.

## Browser extension

- Captures wait in a queue until the daemon confirms them.
- Your own prompt is stored together with the answer; regenerated answers are captured.
- A capture error never breaks the page. The `tabs` permission is gone.

## Before you update

- OAuth clients must be approved once.
- Links with a token in the URL need to be replaced for clients that come through the tunnel.
- Reload the extension and the open chat tabs.

The full steps are in `UPGRADE.md`.

## Not verified

This release was tested in a sandbox and on one Linux machine. Windows, macOS, real Serveo and
Cloudflare tunnels, and live chat sites were not tested for this release.

## Tests

| Suite | Result |
|---|---|
| Python | 3019 passed, 29 skipped |
| Browser extension | 322 passed |
