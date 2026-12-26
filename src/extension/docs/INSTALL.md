# Mnemostroma Browser Extension — Local Installation

> This guide describes installing the extension **without the Chrome Web Store** —
> directly from a folder in developer mode. Works in Chrome, Chromium, Edge and Firefox.

---

## Contents

1. [Simple Installation (Recommended)](#1-simple-installation-recommended)
2. [Advanced Installation (for Developers)](#2-advanced-installation-for-developers)
3. [Step 2 — Start the Mnemostroma Daemon](#3-step-2--start-the-mnemostroma-daemon)
4. [Step 3 — Load the Extension into the Browser](#4-step-3--load-the-extension-into-the-browser)
   - [Chrome / Chromium / Edge](#chrome--chromium--edge)
   - [Firefox](#firefox)
5. [Step 4 — Verify the Installation](#5-step-4--verify-the-installation)
6. [Updating the Extension](#6-updating-the-extension)
7. [Troubleshooting](#7-troubleshooting)

---

## 1. Simple Installation (Recommended)

If you installed Mnemostroma via the standard Python package (`pip`/`pipx`) or with the Windows installer (`mnemostroma-clients-setup.exe`), the extension files are **already on your computer**! You do not need to clone the Git repository or download ZIP archives.

On the first run of the `mnemostroma setup` command or the Windows installer, the ready-to-use compiled extension build is automatically unpacked into your home directory:
* **Linux / macOS**: `~/.mnemostroma/extension` (or `/home/<name>/.mnemostroma/extension`)
* **Windows**: `%USERPROFILE%\.mnemostroma\extension` (or `C:\Users\<Name>\.mnemostroma\extension`)

You can go straight to [Step 3 — Load the Extension into the Browser](#4-step-3--load-the-extension-into-the-browser) and point it to this folder.

---

## 2. Advanced Installation (for Developers)

If you want to take part in developing the extension, modify its source code, build your own distributions or run Vitest tests:

**Option A — clone the repository:**
```bash
git clone https://github.com/GG-QandV/mnemostroma.git
cd mnemostroma/src/extension
```

**Option B — download the ZIP:**
1. Open [https://github.com/GG-QandV/mnemostroma](https://github.com/GG-QandV/mnemostroma)
2. Click **Code → Download ZIP**
3. Unpack the archive to disk
4. Extension path: the `src/extension/` folder (it must contain the `manifest.json` file).

Go to [Step 3 — Load the Extension into the Browser](#4-step-3--load-the-extension-into-the-browser) and point it to this folder.

---

## 3. Step 2 — Start the Mnemostroma Daemon

The extension sends intercepted conversations to your local daemon. Without it the extension icon will be red.

```bash
# Check that the daemon is running and responding
curl http://127.0.0.1:8766/health
# Expected response: {"status":"ok","mcpConfirmed":true}
```

If the daemon is not running — see the [main installation guide](https://github.com/GG-QandV/mnemostroma#readme).

---

## 4. Step 3 — Load the Extension into the Browser

### Chrome / Chromium / Edge

1. Open the browser address bar:
   - Chrome: `chrome://extensions/`
   - Edge: `edge://extensions/`
   - Chromium: `chromium://extensions/`

2. Enable **"Developer mode"** (the toggle in the top right corner).

3. Click the **"Load unpacked"** button (in the top left corner).

4. In the folder picker that opens, select the extension path:
   - **For a simple installation**: select the `extension` folder inside your home `.mnemostroma` directory (`~/.mnemostroma/extension` or `C:\Users\<Name>\.mnemostroma\extension`).
   - **For an advanced installation**: select the `src/extension` folder of your cloned/unpacked repository.

5. The extension will appear in the list with the Mnemostroma icon.

6. Pin the icon to the browser toolbar: click the puzzle icon (extensions) in the toolbar → click the "pin" button next to Mnemostroma.

---

### Firefox

1. Open in the address bar: `about:debugging`

2. Click the **"This Firefox"** tab in the left menu.

3. Click the **"Load Temporary Add-on…"** button.

4. Select the **`manifest.json`** file inside the extension folder (either from `~/.mnemostroma/extension/` or from `src/extension/`).

5. The extension will load successfully and appear in the list.

> **Firefox 121 or newer.** If nothing is captured, allow the sites: click the puzzle icon →
> the gear next to Mnemostroma → "Always allow", or `about:addons` → Mnemostroma → Permissions.

> **Important for Firefox:** a temporary extension is removed on every browser restart.
> For a permanent installation without the store, use [Firefox Developer Edition](https://www.mozilla.org/firefox/developer/) or [Firefox ESR with a signed XPI package](https://extensionworkshop.com/documentation/publish/signing-and-distribution-overview/).

---

## 5. Step 4 — Verify the Installation

1. **Toolbar icon** — click the Mnemostroma icon in the browser toolbar.
2. **Daemon connection status:**
   - 🟢 green — the daemon is running and working.
   - 🟡 yellow — the daemon is reachable, but global conversation capture is paused.
   - 🔴 red — the daemon is unavailable (make sure the service is running).
3. **Check real-time capture:**
   - Open any supported chat (for example, [claude.ai](https://claude.ai) or [chatgpt.com](https://chatgpt.com)).
   - Start a conversation or send a message.
   - After the AI response the icon should confirm successful capture with a green indicator.

---

## 6. Updating the Extension

The daemon refreshes the files in `~/.mnemostroma/extension` when it starts after an upgrade
(`mnemostroma install-extension` does the same by hand). The browser keeps running the old code
until the extension is reloaded: use the **Reload to update** button in the popup, or:

**Chrome / Edge:**
1. Open the `chrome://extensions/` page
2. Find the Mnemostroma block and click the 🔄 (reload) button in the bottom right corner of the card.
   *(Or click the "Update" button in the top bar of the page to reload all unpacked extensions at once).*

**Firefox:**
Reload the temporary extension on the `about:debugging` page with the **"Reload"** button.

---

## 7. Troubleshooting

### Extension Icon Is Red
The local daemon is not running or the ports are taken by another application.
Run this check in a terminal:
```bash
curl http://127.0.0.1:8766/health
```
If a connection error is returned — start the daemon with the `mnemostroma on` command.

### Chrome Warning "Extension Not from the Store"
This is a standard Google Chrome security warning for any locally installed extension. It appears at browser startup, does not interfere with operation and can simply be closed.

### Error "Could not load manifest"
You selected the wrong folder on import. Make sure you select exactly the `extension` folder (for the simple path) or `src/extension` (for the advanced path), which directly contains the `manifest.json` file (and not a parent directory).
