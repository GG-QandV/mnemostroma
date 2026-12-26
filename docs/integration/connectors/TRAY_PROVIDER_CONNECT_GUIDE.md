# Connecting chat providers via the Mnemostroma tray

- **Audience:** end users / alpha testers
- **Version:** 1.1 (2026-12-26)
- **Related:** [tray and extension guide](../../TRAY_AND_EXTENSION_GUIDE.md)

This guide covers connecting **Claude.ai, ChatGPT, Perplexity, Gemini and Grok** to your
Mnemostroma memory tools using the system-tray tunnel menu.

---

## 0. Before you start

| Check | How |
|---|---|
| Daemon running | `mnemostroma status` (or tray shows `Daemon: RUNNING`) |
| Tray running | tray icon visible; on Linux it autostarts via `mnemostroma-ui.service` |
| Tunnel active | tray → **Tunnel →** submenu shows `Tunnel: ACTIVE (<your address>)` |

Serveo without a free account gives a temporary address: set up a permanent one first, see
[permanent URL](../../tunnel/TUNNEL_SETUP.md#permanent-url).

If the tunnel is off: tray → **Tunnel → ▶ Start Tunnel**, wait until the status
line turns ACTIVE.

> The public address is yours alone. If it changes or you switch the tunnel provider,
> copy every URL again and update the connectors.

## 1. Copy your per-client URL from the tray

1. Open tray → **Tunnel →**.
2. When ACTIVE, one submenu appears per connected client:
   - 🤖 **Claude.ai**, 💬 **ChatGPT**, 🔍 **Perplexity**, ✨ **Gemini**, ⚡ **Grok**, 🧠 **Context Memory**
3. Click **📋 Copy URL** inside the client's submenu.
4. Every chat signs in with OAuth. Grok also has **📋 Copy Token**, in case its form
   asks for a token instead of opening our sign-in page.
5. Serveo may show its own warning page first: press the button that continues.
6. On our sign-in page press **Approve on this computer**, then **Allow**. On another device enter the
   secret from `~/.mnemostroma/oauth_consent_secret` instead.

Each submenu's disabled hint line shows where the URL goes for that provider —
the steps below mirror those hints in full.

## 2. Claude.ai

1. Open **claude.ai** → **Customize > Connectors** (Team/Enterprise:
   Organization settings > Connectors).
2. **Add** → **Custom** → **Web** (Pro/Max: **+ Add** → *Add custom connector*).
3. Name: any, e.g. `Mnemostroma Memory`.
4. URL: paste the **Claude.ai** URL from the tray (`…/mcp/claude`).
5. Authentication:
   - **Recommended:** *Sign in now* → OAuth flow → Claude detects our OAuth
     server automatically (dynamic registration); accept the consent screen.
   - Alternative (no OAuth): use **Request headers** and paste a Bearer token —
     get it with `mnemostroma tunnel status`.
6. **Add**, then enable the connector in a chat via **+ → Connectors**.

Transport is Streamable HTTP. Connectors added earlier with `…/sse` keep working, but Claude is
phasing that transport out: replace the address when convenient.

## 3. ChatGPT

OpenAI lists custom MCP servers for **Business** and **Enterprise/Edu**, on the web only. Its help
does not mention Plus/Pro: see whether step 1 offers the item. Developer Mode is not needed.

1. Open **https://chatgpt.com/plugins** → **+** → **Add custom MCP server**.
2. Name: `Mnemostroma Memory`; **Server URL**: the **ChatGPT** URL from the tray
   (`…/mcp/chatgpt`).
3. Authentication: **OAuth**, client ID and client secret empty. If asked how to register the
   client, choose dynamic registration (DCR). A static token is not accepted on this address.
4. Tick **I understand and want to continue** → **Create as a plugin**, check the found tools.
5. Approve on our sign-in page (section 1, step 6).
6. **Install** the new plugin, start a new chat and pick it with `@` (for one message at a time).

Transport is Streamable HTTP on this endpoint.

## 4. Perplexity

1. Open **Perplexity** → sidebar **Plugins** (or **Customize > Connectors**)
   → **Add custom** → **Add MCP connector** → **Remote**.
2. Name: up to 64 chars, e.g. `Mnemostroma Memory`.
3. MCP server URL: paste the **Perplexity** URL from the tray (`…/mcp`).
4. **Advanced**:
   - Authentication: **OAuth** — leave Client ID / Client Secret **empty**;
     the server supports dynamic registration.
   - Transport: **Streamable HTTP** (must match, or validation fails).
5. Tick the custom-connector risk notice → **Add**.
6. Open the connector card on the Plugins page and **authenticate** — the
   connector is inactive until you do.

## 5. Gemini

Google's conditions: a personal account, **English** interface, **History** on.

1. Open **gemini.google.com** on the web → connected apps → add a **custom app**.
2. Paste the **Gemini** URL from the tray (`…/mcp/gemini`) and click **Next**. Leave the
   credentials empty: our server supports dynamic registration.
3. Follow the sign-in steps. In a chat call the app with `@`; it also works in the mobile app.

## 6. Grok

1. Open **grok.com/connectors** → **New Connector** → **Custom**.
2. Paste the **Grok** URL from the tray (`…/mcp/grok`).
3. Complete the sign-in. If the form asks for a token instead, paste the one from
   **📋 Copy Token**.

## 7. Verify

- Ask the chat: *"Search my memory for the last session on project X"* — the
  memory tools should answer.
- Browser extension popup: **MCP Status** should show connected (green).
- Tray → Tunnel status stays ACTIVE during the call.

## 8. Troubleshooting

| Symptom | Cause → fix |
|---|---|
| Everything returns 401 | No valid sign-in: 30 days unused, the consent secret changed, or sign-in not finished → sign in again in the chat; with a token, re-copy it |
| ChatGPT: "Some app settings were rejected" | Your own domain in Cloudflare with **Bot Fight Mode**: it stops ChatGPT's registration. Check Security → Events for `/register`; the free plan has no exception for one path, only switching the mode off for the domain |
| Connector "cannot be validated" | Transport mismatch → pick Streamable HTTP; SSE only for an old Claude connector with `…/sse` |
| `Tunnel: Off` / URL unreachable | tray → Tunnel → **↺ Restart Tunnel**; check `mnemostroma tunnel status` |
| Tools appear but calls fail | Daemon stopped → `mnemostroma on`; check `mnemostroma status` |
| URL changed (non-Cloudflare provider) | Re-copy all per-client URLs from the tray and update each connector |

Security note: unauthenticated access is rejected on every endpoint (401).
Only OAuth sessions and the tunnel token (Claude request headers, Grok) grant access — keep the token
private; OAuth consent grants are managed in the provider UI.
