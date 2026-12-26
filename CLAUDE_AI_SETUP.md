# Mnemostroma + claude.ai: Setup Guide

Two independent parts. Use either one or both:

- **Memory tools:** Claude in claude.ai calls the Mnemostroma MCP tools through a tunnel.
- **Chat capture:** the browser extension saves your conversations. It needs no tunnel.

Both need the daemon: `mnemostroma on`. The MCP servers start with it, there is nothing else to run.

---

## 1. Memory tools

1. Start the tunnel:

   ```bash
   mnemostroma tunnel start
   ```

   It prints a URL for every chat. The Claude one ends with `/mcp/claude`. You can also copy it from
   the tray: **Tunnel → Claude.ai → Copy URL**.
2. In claude.ai open **Customize → Connectors → Add → Custom → Web**.
3. Name: `Mnemostroma Memory`. URL: the one from step 1. Leave the OAuth client ID and secret empty.
4. Start the sign-in. On the Mnemostroma page press **Approve on this computer**, then **Allow**.
   On another device enter the secret from `~/.mnemostroma/oauth_consent_secret`.
5. Enable the connector in a chat: **+ → Connectors**.

Without OAuth: add the request header `Authorization: Bearer <token>`; the token is shown by
`mnemostroma tunnel status`.

A connector added earlier with `…/sse` still works, but Claude is phasing that transport out.
Replace its URL with `…/mcp/claude`.

Other chats: [connection guide](docs/integration/connectors/TRAY_PROVIDER_CONNECT_GUIDE.md).
An address on your own domain: [permanent URL](docs/tunnel/TUNNEL_SETUP.md#permanent-url).

## 2. Chat capture

1. Open `chrome://extensions` and enable **Developer mode**.
2. Click **Load unpacked** and choose `~/.mnemostroma/extension`
   (Windows: `%USERPROFILE%\.mnemostroma\extension`). `mnemostroma setup` puts the files there.
3. Reload the open claude.ai tabs. A green icon means that the daemon answers.

Firefox, updates and details: [extension guide](docs/TRAY_AND_EXTENSION_GUIDE.md#browser-extension).

## Troubleshooting

| Symptom | Fix |
|---|---|
| Extension icon is red | The daemon is not running: `mnemostroma on` |
| Icon is yellow with `!` | Open the popup, it names the reason |
| Claude cannot connect | `mnemostroma tunnel status`; compare the URL in Claude with the one shown |
| 401 | Sign in again in the connector settings |
| 404 | The URL has no `/mcp/claude` at the end |
| The sign-in page refuses the secret | Copy it again from `~/.mnemostroma/oauth_consent_secret` |

## Security

- Every MCP address refuses a request without a sign-in or the tunnel token.
- An approval lasts until 30 days pass without use. A new secret in `oauth_consent_secret` withdraws all
  approvals.
- The extension talks only to `127.0.0.1:8766`, which the tunnel does not expose.
