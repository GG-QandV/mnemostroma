# Release Notes — Mnemostroma v2.6.11

> **Date:** 2026-12-26

Web chats connect to your memory again, and the browser extension reads the current sites. If you use
the tunnel or the extension, please update.

## Web chats

- **Gemini** can be connected. **Claude** gets a Streamable HTTP address, **Grok** signs in with OAuth.
  Every chat has an address of its own: `/mcp/claude`, `/mcp/chatgpt`, `/mcp/gemini`, `/mcp/grok` and
  `/mcp` for Perplexity.
- **One button instead of a secret.** On the computer where Mnemostroma runs, press *Approve on this
  computer*, then *Allow*. The secret is needed only on another device.
- The tray, the extension and the terminal show the same current addresses and steps.

## Tunnel through Serveo

- The first sign-in no longer ends with `invalid_request` after Serveo's warning page.
- A tunnel that expired, lost its address or was idle for long connects again by itself, on every system.
- `mnemostroma tunnel start` tells how to get a permanent address with a free Serveo account. Without an
  account Serveo ends a tunnel after 10 minutes.
- A key made only for Serveo, `~/.ssh/id_serveo`, is used when it exists.

## Browser extension 1.4.0

- ChatGPT, Grok and DeepSeek are read in their current formats. The end of an answer no longer depends on
  the name or language of a button.
- An answer is stored once and with its own question. Opening an old chat stores nothing again.
- When no answer is found on a site, the popup says so. Firefox 121 and newer is supported.

## Tray and tools

- *Hard RAM Reset* starts the services again. Before, it left memory switched off.
- The tray stays when the daemon stops and shows *Offline*.
- `content_search` respects `top_k`.

## Good to know

- **Your own domain in Cloudflare:** *Bot Fight Mode* stops ChatGPT from registering ("Some app settings
  were rejected"). On the free plan it can only be switched off for the whole domain.
- The extension now loads the list of page selectors from this repository. Copies of older versions
  read it too.

## Update

Follow `UPGRADE.md`. The database format does not change. If you come from v2.6.6 or earlier, read the
notes of v2.6.8 first.

## Tests

ChatGPT was connected and used through a Cloudflare tunnel. The sign-in was checked live through a Serveo
tunnel, temporary and with a permanent name, with a test client. The extension was checked in Chrome and
Firefox on imitations of six sites. All on Linux.

**Not tested live:** Windows, macOS, a real chat through Serveo, the other four chats, capture on the
sites themselves, and the automatic reconnect of an idle or expired Serveo tunnel (automated tests only).
