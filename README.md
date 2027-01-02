# Mnemostroma

### The memory layer for AI agents

![Version](https://img.shields.io/badge/version-v2.7.1-blue)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![Tests](https://img.shields.io/badge/tests-1899%20passing-brightgreen)
![License](https://img.shields.io/badge/license-FSL--1.1--MIT-lightgrey)

> *μνήμη (mnḗmē, memory) + στρῶμα (strôma, layer) — the substrate everything rests on.*

> **v2.7.1 is stable.** **NEW in v2.5.0:** HTTP Read Adapter (port 8762) — ultra-low latency REST endpoint for CLI/scripts/browsers. See [TRANSPORT_COMPARISON_v2.5.md](./docs/integration/TRANSPORT_COMPARISON_v2.5.md).
> **NEW:** Gateway Provider Dispatch — OpenAI-compatible non-streaming Chat Completions with memory injection, observation, admission control and response normalization. See [GATEWAY_PROVIDER.md](./docs/GATEWAY_PROVIDER.md).

---

You open a new chat. Explain everything again.
The model has no idea what you decided last week.
What's blocked. What's off the table. What matters.

You're not talking to an agent. You're talking to a goldfish with a PhD.

**Mnemostroma fixes that.**

It sits between you and your AI — silent, invisible, always on.
You keep working. Mnemostroma watches, learns, remembers.

Next session? Your agent already knows the context.
No prompting tricks. No pasting logs. No "as I mentioned before."

---

## What it does

Every time you work with an AI agent, Mnemostroma:

- **Catches what matters** — decisions, constraints, key facts — automatically
- **Compresses it smartly** — not a transcript, a distilled memory
- **Surfaces it when relevant** — without you asking
- **Forgets gracefully** — old stuff fades, critical stuff stays forever
- **Works offline** — your memory, your machine, no cloud

---

A dual-stream async pipeline (Observer + Content) backed by 5 memory layers and
a Formal Hexagonal Architecture — strictly decoupled via Ports and Repository Adapters
(SessionRepo, PrecisionRepo) over SQLite WAL. All in ~700 MB of RAM with the models loaded (measured on Linux, 770 MB at the peak), ~0.2 s search.

---

## How it works

```
Your Agent
    │
    ├── OBSERVER (async sidecar — writes)
    │     Watches all I/O, extracts entities, embeds, scores, indexes
    │     Agent never writes memory — Observer does it silently
    │
    ├── AGENT TOOLS (read-only, via MCP)
    │     ctx_semantic()  → find by meaning         ~0.2 s
    │     ctx_anchors()   → decisions, deadlines    <0.1ms
    │     ctx_search()    → find by tags            <0.1ms
    │     ctx_bridge()    → session handoff packet  <0.01ms
    │
    └── CONTENT BRANCH (versioned artifacts)
          Code, chapters, configs — with diffs and why_changed
```

**The agent never writes memory.** It only reads and acts. Observer handles everything else.

---

### Architecture Diagram

```mermaid
graph TD
    %% Block styling (Dark Mode / Cyan Accents)
    classDef core fill:#111116,stroke:#00f0ff,stroke-width:2px,color:#e2e8f0;
    classDef agent fill:#1a1a24,stroke:#fff,stroke-width:2px,color:#fff;
    classDef shell fill:#1a1a24,stroke:#ff003c,stroke-width:1px,color:#ff003c,stroke-dasharray: 5 5;
    classDef memory fill:#0a0a0c,stroke:#00c3d0,stroke-width:1px,color:#fff;
    classDef fact fill:#111116,stroke:#eab308,stroke-width:2px,color:#eab308;

    User((User / App)) <==> AI[AI Agent]

    subgraph Mnemostroma [Mnemostroma Cognitive Framework]
        direction TB

        Observer[The Observer<br>RAM Hot Buffer]
        Dreamer[The Dreamer<br>Background Distillation]

        subgraph Hulling [The Hulling Process]
            direction LR
            Shell[The Shell<br>Noise & Syntax<br>DISCARDED]
            Kernels[The Kernels<br>Entities & Context<br>EXTRACTED]
        end

        subgraph Strata [Memory Strata / Fixed 600MB Limit]
            direction TB
            Ledger[The Ledger / Fact Vault<br>Exact Data: Dates, URLs, Names]
            Exp[Experience Layer<br>Mid-term / Fading Context]
            Subc[The Subconscious<br>Eternal Embedding / Core Rules]

            Exp == "Extracts Flags & Markers" ==> Subc
            Subc -. "Applies Constraints" .-> Exp
        end

        AI -- "Current Task Context" --> Observer
        Observer -- "Raw Session Data" --> Dreamer

        Dreamer -- "Cracks the context" --> Hulling
        Hulling -. "Drops conversational noise" .-> Shell
        Hulling -- "Sorts extracted entities" --> Strata

        Kernels -- "Immutable Data" --> Ledger
        Kernels -- "Working Context" --> Exp
    end

    Ledger -- "Injects Hard Facts" --> AI
    Exp -- "Injects Recent Context" --> AI
    Subc -- "Injects Eternal Rules" --> AI

    class Observer,Dreamer core;
    class AI agent;
    class Shell shell;
    class Exp,Subc memory;
    class Ledger fact;
```

---

**Example — memory retrieval in action:**

```
You:   "What did we decide about the auth flow last week?"
Agent: (silently calls ctx_semantic("auth flow decision"))
       "We decided to use short-lived JWT tokens with refresh via
        Redis — no sessions on the server side."
```

No prompting tricks. No copy-pasting logs. The agent just knows.
**Core product is RAM-only by default** for speed. Reliability is guaranteed by a formal `PersistenceLayer` (Phase 9.2), which manages asynchronous SQLite WAL writes and provides a strict isolation boundary between memory logic and storage.

---

## Memory model

What comes up by itself **dissolves** with time. The full text stays on your disk and can be searched.

```
Day 1:    Full detail — brief, anchors, precision data, embedding
Week:     Detail fades — precision moves to SQLite
Month:    Anchors shrink to one line, unless used again
Always:   Full text, brief, tags and embedding — found when you search
```

What you use stays vivid. What you don't fades gradually.
Principles never dissolve. Decisions persist. Phone numbers expire.

This is not a database with TTL. This is how human memory works.

---

## Status

**Current:** v2.7.1 | 2027-01-02

| Component | Status |
|---|---|
| Core backend — Observer, Memory, Storage | ✅ DONE — 1899 tests |
| Golden Standard Launch (Shell Guards) | ✅ DONE — v1.11.1 |
| Anchor Layer / Emotional Patterns | ✅ DONE |
| Implicit Feedback (v1.5) | ✅ DONE |
| PersistenceLayer Split (Phase 9.2) | ✅ DONE — v1.7.1 |
| CLI User Mode (setup/on/off/status) | ✅ DONE — v1.7.1 |
| MCP Server (stdio + SSE) | ✅ DONE |
| Continuation Detection & Mention Type | ✅ DONE |
| Decay Engine & Dreamer | ✅ DONE — Stage C/D |
| Passthrough HTTPS Proxy (:8767) | ✅ DONE — v1.7.5 |
| `mnemo` launcher with proxy failsafe | ✅ DONE — v1.7.5 |
| Model install CLI | ✅ DONE |
| **Daemon auto-start scripts** | ✅ DONE — Linux (systemd), macOS, Win |
| **Hexagonal Storage Refactor** | ✅ DONE — v1.8.0 |
| **Browser Extension v1.4.0** | ✅ DONE — 6 sites, Chrome and Firefox |
| **Remote MCP Tunnel — Serveo or Cloudflare, OAuth** | ✅ DONE — 5 web chats |
| **Tunnel UI Controls — Tray menu + Extension ring** | ✅ DONE |
| **Tunnel Headless Launch — Path resolution, PID restore, atomic state** | ✅ DONE |
| **Windows 10/11 Compatibility — Task Scheduler, DPI, tooltip** | ✅ DONE |
| **SSE + HTTP Adapters embedded in daemon** | ✅ DONE — v2.3.2 |

---

## Installation

**Requires Python 3.12, 3.13 or 3.14** (Intel Macs: 3.12 or 3.13) and git.

**Fedora, RHEL, AlmaLinux, Rocky Linux** (9 or 10): run this first. The Python of the system is too new on Fedora 45 and too old on RHEL 9.

```bash
sudo dnf install -y git-core python3.14
```

> **v2.7.1 is stable.** **NEW in v2.5.0:** HTTP Read Adapter (port 8762) — ultra-low latency REST endpoint for CLI/scripts/browsers. See [TRANSPORT_COMPARISON_v2.5.md](./docs/integration/TRANSPORT_COMPARISON_v2.5.md).

---

### Option A — Automatic (Recommended for Linux)

One command to rule them all. Creates venv, installs everything (including tray/sse), and configures systemd:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-daemon.sh)
```

---

### Option B — pipx (Ubuntu / Debian)

Isolated install for PEP 668 systems. On Fedora and RHEL use Option A:

```bash
# Install pipx if missing
sudo apt update && sudo apt install -y pipx python3-gi gir1.2-appindicator3-0.1
pipx ensurepath

# Install Mnemostroma with ALL features (tray, sse, watch)
pipx install "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git"

# Setup environment (models, certs)
mnemostroma setup
```

---

### Option C — macOS / Windows

**macOS:**

```bash
python3 -m venv ~/.mnemostroma/venv
~/.mnemostroma/venv/bin/pip install "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git"
~/.mnemostroma/venv/bin/mnemostroma setup
~/.mnemostroma/venv/bin/mnemostroma service install   # autostart at login
```

**Windows — installation:**

> ⚠️ **Install Git first** — it is required to download Mnemostroma.
>
> 👉 **[Download Git for Windows](https://git-scm.com/download/win)** — install it with the default settings.
>
> Python is installed automatically during the Mnemostroma installation.

**Step 1.** Download the installer file:

👉 **[Download install-windows.bat](https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-windows.bat)**

*(right-click → "Save link as" → Desktop or the Downloads folder)*

**Step 2.** Right-click `install-windows.bat` → **Run as administrator**.

A black window will appear — that is normal. The installer will automatically:
- check for Python 3.12–3.14 and install it if needed
- download Mnemostroma (~300 MB of AI models)
- set up autostart at Windows sign-in

**Step 3.** Wait for the message `Done. You can close this window.` and close the window.

> 💡 If Windows shows "Unknown publisher" — click **"More info" → "Run anyway"**.
> On a family PC — run the installer under each user account separately.

**What is created after installation:**

| File | Purpose |
|---|---|
| `%USERPROFILE%\.mnemostroma\install.log` | Full installation log for diagnostics |
| `%USERPROFILE%\.mnemostroma\install-manifest.json` | Installation manifest (used on uninstall) |
| `%USERPROFILE%\.mnemostroma\daemon.log` | Daemon log |

> 🤖 **If something goes wrong:** open `install.log` from the `%USERPROFILE%\.mnemostroma\` folder,
> copy its contents and paste into [ChatGPT](https://chat.openai.com), [Claude](https://claude.ai) or [Gemini](https://gemini.google.com) asking "what went wrong here?".

**Uninstall:**

👉 **[Download uninstall-windows.bat](https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/uninstall-windows.bat)**

Double-click — it removes the autostart tasks, PATH entry and venv. Memory data is asked about separately.

<details>
<summary>Manual installation (for advanced users)</summary>

```powershell
py -3.12 -m venv "$env:USERPROFILE\.mnemostroma\venv"
& "$env:USERPROFILE\.mnemostroma\venv\Scripts\pip" install "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git"
& "$env:USERPROFILE\.mnemostroma\venv\Scripts\mnemostroma" setup
& "$env:USERPROFILE\.mnemostroma\venv\Scripts\mnemostroma" service install   # as Administrator
```

</details>

---



### Installation Extras

| Extra    | Installs         | Requirement                      |
| -------- | ---------------- | -------------------------------- |
| `[all]`  | **Everything**   | Recommended for full UX          |
| `[tray]` | System tray icon | Requires `PyQt6` + system libs   |
| `[sse]`  | HTTPS/SSE proxy  | Requires `uvicorn` + `starlette` |

> [!IMPORTANT]
> **Linux Tray Dependencies:**
> Native tray support requires: `sudo apt install python3-gi gir1.2-appindicator3-0.1`.
> On Fedora and RHEL: `sudo dnf install libglvnd-glx libglvnd-egl fontconfig libxkbcommon-x11 xcb-util-cursor xcb-util-keysyms xcb-util-wm`. GNOME shows tray icons only with the extension `gnome-shell-extension-appindicator`.
> Without these, the `tray` command will fall back to PyQt6 or provide an error message.

---

### Quick Start

1. **Install** via one of the options above.
2. **Setup**: Run `mnemostroma setup`. This downloads ~300 MB of models.
3. **Start**: `mnemostroma on`
4. **Dashboard**: `mnemostroma tray` (or `mnemostroma watch` for terminal)

---

### Troubleshooting

**`error: externally-managed-environment`**
Use **Option A** or **Option B**. Do not use `pip install` on modern Ubuntu/Debian.

**`tray` command fails**
Ensure you installed with `[all]` or `[tray]`. On Linux, check the system packages above.

**`mnemostroma: command not found`**
Ensure your PATH is updated (run `pipx ensurepath` or `source ~/.bashrc`).

**Windows-specific errors:**

| Error | Cause | Fix |
|---|---|---|
| `pip is not recognized` | Python not in PATH | Reinstall Python with "Add to PATH" checked |
| `mnemostroma is not recognized` | `Scripts\` not in PATH | Close and reopen PowerShell |
| `git is not recognized` | Git not installed | Install from [git-scm.com](https://git-scm.com) |
| `Register-ScheduledTask` error | Group Policy restriction | Run PowerShell as Administrator |

---

## Quick Start

```bash
mnemostroma setup        # Create ~/.mnemostroma/, download models (~300 MB), generate TLS cert + mnemo launcher
mnemostroma on           # Start daemon in background
mnemostroma status       # Check health, RAM usage, session count
mnemostroma off          # Stop daemon
```

**With passthrough proxy (captures Claude Code sessions into memory):**

```bash
mnemostroma service install   # Once: daemon, proxy on :8767, watchdog and tray as services
mnemostroma on                # Start them
mnemo                    # Launch Claude Code through the proxy (falls back to direct if proxy is down)
```

## Updating

To update Mnemostroma to the latest version (including dependencies and services):

```bash
bash scripts/update.sh
```

This script handles:
- Gracefully shutting down all background services and killing zombie processes
- Git pulling the latest changes
- Syncing and unpacking the browser extension
- Dependency synchronization via `uv` (or `pip`)
- Service restoration and startup (including the Tunnel and UI)

Coming from v2.6.12 or earlier? Run `mnemostroma db-dump-time 24` before you start it again: one automatic
copy of the database a day, the last two are kept. See [UPGRADE.md](UPGRADE.md).

---

**Register as autostart service:**

| OS      | Command                       | Backend             |
| ------- | ----------------------------- | ------------------- |
| Linux   | `mnemostroma service install` | systemd user unit   |
| macOS   | `mnemostroma service install` | launchd LaunchAgent |
| Windows | `mnemostroma service install` | Task Scheduler      |

> **Windows note:** Signals `SIGUSR1/2` (flush/dump) are unavailable on Windows. Use `mnemostroma off` and `mnemostroma on` instead. For the best experience, WSL2 (Ubuntu) is recommended.

**Management commands:**

```bash
mnemostroma config list       # View all 80+ tunable parameters
mnemostroma logs --days 7     # Memory growth and calibration report
mnemostroma watch             # Live terminal dashboard
mnemostroma principles        # What the memory holds as principles; 'lower <id>' makes one an ordinary note
mnemostroma tray              # System tray indicator (requires [tray] extra)
```

**Emergency Operations (Crash/Zombie cleanup):**
If Mnemostroma terminals hang, multiple daemon instances collide, or RAM refuses to release after a bad upgrade/crash:

- **Via CLI:** Run `python3 scripts/clean-zombies.py` in the project root. It auto-locates your `venv`, gracefully stops systemd services, and aggressively hunts and kills all lingering processes from RAM without affecting your databases.
- **Via Tray:** Select **"Hard RAM Reset (Emergency)"** from the Mnemostroma Tray menu to execute this silently.

> **Note:** if `tray` command is missing or fails, ensure you installed the extra:
> `pip install "mnemostroma[tray]"`

> **Next step:** Set up daemon auto-start on your OS ([Linux](./scripts/linux/README.md) | [macOS](./scripts/macos/README.md) | [Windows](./scripts/windows/README.md)) — see [Daemon Installation Guide →](./scripts/README.md)

---

## Model Setup

Downloaded automatically during `mnemostroma setup` (~300 MB total):

| Model                        | Size    | Role                                |
| ---------------------------- | ------- | ----------------------------------- |
| `multilingual-e5-small` INT8 | ~117 MB | Session + content embedder (384d)   |
| `distilbert-ner` INT8        | ~60 MB  | Named entity recognition            |
| `tinybert-l2-v2` INT8        | ~7 MB   | Cross-encoder reranking (lazy load) |

---

## Stack

No torch. No transformers. No LangChain. No Docker. No Redis. No cloud.

| Component                  | Disk                               | Role                              |
| -------------------------- | ---------------------------------- | --------------------------------- |
| multilingual-e5-small INT8 | ~117 MB                            | Session & content embedder (384d) |
| distilbert-ner INT8        | ~60 MB                             | HybridNER                         |
| TinyBERT-L-2-v2 INT8       | ~7 MB                              | Reranker (lazy)                   |
| **Total working set**      | **~300 MB disk · ~700 MB RAM with the models loaded** |

Core dependencies: `onnxruntime, tokenizers, sentencepiece, numpy, lz4, aiosqlite`

---

## <img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/terminal-thin.svg" width="28" height="28" align="center" /> API surface (11 tools via MCP)

**Recollection (7):**

- `ctx_full(id)`: Full-text version from SQLite (for exact quoting)
- `ctx_anchors(type)`: Subconscious anchors (decisions, facts, deadlines)
- `ctx_precision(type)`: Exact data (links, formulas, quotes)
- `ctx_bridge()`: Structured context handoff packet for next agent
- `content_search(query)`: Semantic search over artifacts (code, docs). With `tool_hints.enabled` it adds up to three earlier decisions on the subject
- `content_raw(id, version)`: Full source retrieval (expensive)
- `content_history(id)`: Version lineage and change log

**Navigation (4):**

- `ctx_semantic(query, after, before)`: Search by meaning and words (about 0.2 s in a memory of 8000 notes). `after` and `before` are optional dates, both days included: `after="2026-12-14", before="2026-12-14"` looks only at that day
- `ctx_get(id)`: Retrieve specific session by ID
- `ctx_search(tags)`: Tag-based search (precise, multi-language)
- `ctx_recent(days, after, before)`: Sessions of the last days, or between two dates

> [!NOTE]
> `ctx_active` is removed — current context is injected via `<memorycontext>` in the system prompt automatically. `ctx_urgent` is merged into `ctx_anchors(type="deadline")`. `ctx_load` is daemon-internal only.

**Observer Principle:** You never call "save_memory". The Observer watches your conversation and handles everything in the background. Tools are for *reading* memory, not writing it.


---

## <img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/browser-thin.svg" width="28" height="28" align="center" /> Browser Integration (Mnemostroma Extension)

<img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/head-circuit-256.png" width="100" align="right" />

Mnemostroma includes a lightweight, secure browser extension that allows you to seamlessly feed chat contexts from leading LLM interfaces into your local memory layer.

> [!IMPORTANT]
> **Architectural principle of integration with public web chats (Claude.ai, ChatGPT.com, etc.):**
> * **A web chat cannot reach MCP on your computer directly.** It needs a public address, see the Remote MCP section below. Saving your chats does not need it.
> * For this reason the interaction is split according to Mnemostroma's fundamental invariant:
>   1. **Memory writing (Browser → Mnemostroma)**: the Mnemostroma browser extension acts as a **"silent observer" (Silent Observer)**. It runs in the background, automatically intercepts your messages and AI responses on supported sites and sends them to the local Mnemostroma database via the daemon's internal WebSocket server (`127.0.0.1:8766`).
>   2. **Memory reading (Mnemostroma → Agents in IDE/CLI)**: reading the accumulated memory context is performed by your local AI assistant (Cursor, VS Code, Claude Desktop, Claude Code), which connects to the Mnemostroma daemon over the standard MCP protocol, or by a web chat through the tunnel.
>
> Thus, to save web chats you **do not need to configure MCP**. Just install the extension and memory will start accumulating automatically!

### Supported Chat Interfaces:
- **Claude** (`claude.ai`)
- **ChatGPT** (`chatgpt.com`)
- **Gemini** (`gemini.google.com`)
- **DeepSeek** (`chat.deepseek.com`)
- **Perplexity** (`perplexity.ai`)
- **Grok** (`x.ai` / `grok.com`)

### <img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/lightning-thin.svg" width="20" height="20" align="center" /> Quick Extension Installation:

For a detailed step-by-step guide with platform-specific instructions, see the dedicated [Browser Extension Installation Guide](./src/extension/docs/INSTALL.md#1-simple-installation-recommended).

1. **Prepare Extension Files**:
   - **Simple Path (Recommended)**: Run `mnemostroma setup` (or use the Windows Clients Installer) to automatically extract the compiled extension to `~/.mnemostroma/extension`. **No Git or download required.**
   - **Developer Path**: Clone this repository and use the `src/extension` directory directly.
2. Open your browser extension settings page (e.g. `chrome://extensions/` in Chrome or Edge, or `about:debugging` in Firefox).
3. Enable **"Developer mode"** in the top right.
4. Click **"Load unpacked"** (or "Load Temporary Add-on" in Firefox) and select the extension directory:
   - For **Simple Path**: Choose `~/.mnemostroma/extension` (Linux/macOS) or `%USERPROFILE%\.mnemostroma\extension` (Windows).
   - For **Developer Path**: Choose `src/extension` inside your Mnemostroma repository.
5. The extension will automatically connect to your local Mnemostroma daemon (`http://127.0.0.1:8766`).

### <img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/traffic-signal-thin.svg" width="20" height="20" align="center" /> Action Icon & Badge Indicators:
The Mnemostroma icon in your extension bar is fully functional and uses colors + text badges to show real-time connectivity status:

- **Active (Green badge / Clean)**: Everything is perfect. The local daemon is active, global capture is enabled, and the last memory stream POST request was successful.
- **Warning (Yellow badge / `!` marker)**: Warning status. The daemon is running, but either global memory capture is paused in the popup menu, the current site is disabled, the last POST request failed, no answer could be found on a site, or an updated extension waits for a reload (the popup says which).
- **Offline (Red badge / `X` marker)**: Offline. The extension cannot connect to the Mnemostroma daemon. Make sure the daemon is running (`mnemostroma start` or universal script).

### Tunnel Ring Indicator
A circular ring around the extension icon shows tunnel status independently:

- **Green ring** — Tunnel active. The public URL is known and the tunnel is running. Memory tools are available to web chats.
- **Yellow pulsing ring** — Tunnel starting. The process is alive but the URL is not known yet (transient state during launch).
- **No ring** — Tunnel off. No tunnel process and no URL.

The ring updates every 1.5 s while the popup is open; the popup asks the daemon on port 8766. Click the tunnel status text in the popup to start/stop the tunnel directly from the extension.

---

## <img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/plug-thin.svg" width="28" height="28" align="center" /> Connecting to LLM (MCP)

The daemon must be running before any client connects.

**Choose your OS for detailed configuration:**

- [Linux (systemd)](./scripts/linux/README.md)
- [macOS (launchd)](./scripts/macos/README.md)
- [Windows (Task Scheduler)](./scripts/windows/README.md)

### Installation & Deployment

The easiest way to install Mnemostroma is to use the universal installer script. It automatically detects your OS, sets up a virtual environment, and registers background services.

```bash
bash scripts/install-daemon.sh
```

#### Linux (systemd)

The installer sets up **five** systemd user units:

- `mnemostroma-daemon.service` — Main daemon: Observer, Memory, Storage
- `mnemostroma-proxy.service` — HTTPS proxy + SSE Adapter (Claude Code)
- `mnemostroma-watchdog.service` — Automated health monitor and recovery
- `mnemostroma-ui.service` — System tray status icon
- `mnemostroma-sse.service` — **no longer installed**: SSE runs inside the daemon (see UPGRADE.md)
- `mnemostroma-tunnel.service` — tunnel (Serveo or Cloudflare) + MCP OAuth Adapter

**Quick Commands (Linux):**

```bash
mnemostroma status   # View status of all services
mnemo-logs           # Tail daemon logs
mnemo-restart        # Full stack restart
```

> `mnemo-logs` and `mnemo-restart` are shell aliases created by
> `scripts/install-daemon.sh` — they exist only after that installer has run and the
> shell rc has been reloaded. With a plain pip install, use
> `systemctl --user restart mnemostroma-daemon.service` or `mnemostroma off && mnemostroma on`.

#### macOS (launchd)

Installs three LaunchAgents: `com.mnemostroma.daemon`, `com.mnemostroma.proxy`, `com.mnemostroma.watchdog`.

**Quick Commands (macOS):**

```bash
mnemostroma on
mnemostroma off
tail -f ~/.mnemostroma/daemon.log
```

#### Windows (Task Scheduler)

Registers three persistent tasks in Windows Task Scheduler (Daemon, Proxy, Watchdog). Registering them needs administrator rights.

```powershell
Invoke-WebRequest -Uri "https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-windows.ps1" -OutFile "$env:TEMP\mnemo-install.ps1"
powershell -ExecutionPolicy Bypass -File "$env:TEMP\mnemo-install.ps1"
```

> **Architecture note:** Clients (VS Code, Claude Code, Cursor) will spawn lightweight adapter processes (~70 MB) that connect to this daemon via socket. The daemon persists to maintain cross-session memory; adapters are ephemeral.

### Claude.ai and other web chats

A web chat reaches your memory through the tunnel, see the Remote MCP section below.
Claude.ai step by step: [Claude.ai Setup Guide](./docs/CLAUDE_AI_SETUP.md).

---

## <img src="https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/src/extension/assets/plug-thin.svg" width="28" height="28" align="center" /> Remote MCP — Web Chat Integration

Connect Mnemostroma to **Claude.ai**, **ChatGPT**, **Perplexity**, **Gemini**, and **Grok**
directly in the browser — no extension needed.

> **How it works in plain language:**
> Your Mnemostroma runs on your computer. Web chats (Claude.ai, ChatGPT etc.)
> live on remote servers and can't reach `localhost`. The tunnel creates a
> temporary secure public URL that points to your machine — the chat connects
> to that URL, talks to Mnemostroma, and you get memory in your web browser
> just like in Claude Code or VS Code.

### Quick Start (3 steps)

**Step 1.** Make sure the daemon is running:
```bash
mnemostroma on
mnemostroma status   # daemon RUNNING ✓
```

**Step 2.** Start the tunnel:
```bash
mnemostroma tunnel start
```

The command prints the public address and a separate URL for every chat. The same URLs are in the
tray (**Tunnel →** the chat **→ Copy URL**).

The tunnel goes through Serveo (needs `ssh`). For Cloudflare run
`mnemostroma tunnel start --provider cloudflare`: `cloudflared` (~35 MB) is downloaded on the first run.

**Step 3.** Add the URL of your chat, choose **OAuth** and leave the client ID and secret empty:

| Chat | URL | Where to paste |
|---|---|---|
| **Claude.ai** | `<tunnel>/mcp/claude` | Customize → Connectors → Add → Custom → Web |
| **ChatGPT** | `<tunnel>/mcp/chatgpt` | [chatgpt.com/plugins](https://chatgpt.com/plugins) → + → Add custom MCP server; then install the plugin |
| **Perplexity** | `<tunnel>/mcp` | Plugins → Add custom → Add MCP connector → Remote; transport Streamable HTTP |
| **Gemini** | `<tunnel>/mcp/gemini` | Connected apps → custom app; needs an English interface and History on |
| **Grok** | `<tunnel>/mcp/grok` | [grok.com/connectors](https://grok.com/connectors) → New Connector → Custom; if it asks for a token, see `mnemostroma tunnel status` |

On the sign-in page that opens, press **Approve on this computer**, then **Allow**. On another device enter
the secret from `~/.mnemostroma/oauth_consent_secret`.
Plans and details per chat: [connection guide](docs/integration/connectors/TRAY_PROVIDER_CONNECT_GUIDE.md).

> **Note:** Without a free Serveo account the tunnel ends after 10 minutes and its address may change.
> A free Cloudflare URL changes at every start. For a permanent URL, see [Permanent Tunnel Setup](docs/tunnel/TUNNEL_SETUP.md).

### Register as autostart service

```bash
mnemostroma service install --component tunnel
```

| OS | Backend |
|---|---|
| Linux | systemd user unit `mnemostroma-tunnel.service` |
| macOS, Windows | not available yet: run `mnemostroma tunnel start` after login |

### Tunnel CLI reference

```bash
mnemostroma tunnel start     # Start tunnel + adapter in the background (--foreground to stay attached)
mnemostroma tunnel restart   # Restart it
mnemostroma tunnel stop      # Stop it
mnemostroma tunnel status    # Show public URL and token
```

### Tray Tunnel Controls

When running `mnemostroma tray`, the system tray icon includes a **Tunnel** submenu:

| Menu item | Action |
|---|---|
| **Tunnel: Active / Starting… / Off** | Status line (not clickable, auto-updates every 5s) |
| One line per chat | **Copy URL**, and **Copy Token** for Grok |
| **▶ Start Tunnel** | Start the tunnel + OAuth adapter (disabled when already active) |
| **■ Stop Tunnel** | Gracefully stop the tunnel |
| **↺ Restart Tunnel** | Run `mnemostroma tunnel restart` and tell the result |
| **✕ Force Kill Tunnel (Emergency)** | After a confirmation, stop the tunnel and kill its leftover processes |

The tray reads the tunnel state from files in `~/.mnemostroma`, the daemon is not needed for that.

### Security notes

- The tunnel uses a dedicated `~/.mnemostroma/tunnel_token` — isolated from
  your local `sse_token`. Revoking tunnel access doesn't affect local IDE connections.
- All traffic between the chat and Mnemostroma is encrypted with HTTPS up to the tunnel provider (Serveo or Cloudflare), which forwards it to you.
- Every chat signs in with OAuth 2.0 and PKCE; Claude and Grok can use the tunnel token instead. Access is granted only after you approve it: on the computer where Mnemostroma runs, or with the secret from `~/.mnemostroma/oauth_consent_secret`. The approval survives restarts; changing the secret withdraws all approvals.
- Links with a key in the URL (Grok) carry a key derived from the token, not the token itself. Copy them from the tray, the extension or `/mcp-config`.
- Only MCP messages (tool calls and their results) pass through the tunnel, not the chats the extension saves.

---

### Claude Desktop

**`claude_desktop_config.json`** — same config on all platforms:

```json
{
  "mcpServers": {
    "mnemostroma": {
      "command": "mnemostroma",
      "args": ["mcp"]
    }
  }
}
```

> **Windows:** If `mnemostroma` is not in PATH, use the full path:
> `C:\Users\<YourName>\AppData\Local\Programs\Python\Python312\Scripts\mnemostroma.exe`

Config file locations:

- **Linux/macOS:** `~/.config/Claude/claude_desktop_config.json`
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

---

### Claude Code (CLI)

Claude Code uses the stdio adapter. Run `mnemostroma setup` first — it prints the ready-to-paste config.

**`~/.claude.json`** — `mcpServers` block:

**Linux / macOS:**

```json
{
  "mcpServers": {
    "mnemostroma": {
      "command": "/home/<yourname>/.local/bin/mnemostroma",
      "args": ["mcp"]
    }
  }
}
```

**Windows (PowerShell):**

```json
{
  "mcpServers": {
    "mnemostroma": {
      "command": "C:\\Users\\<YourName>\\AppData\\Local\\Programs\\Python\\Python312\\Scripts\\mnemostroma.exe",
      "args": ["mcp"]
    }
  }
}
```

> Find the correct path: `where mnemostroma` (Windows) / `which mnemostroma` (Linux/macOS)

---

### Claude Code — recorded through a local proxy

Claude Code, its desktop app and the terminal, reaches Anthropic through the proxy on port 8767. Your messages,
the answers and the results of tools go to the Observer; of files only the names are kept. Requires
`mnemostroma[sse]`. The command below was tested on Linux only.

```bash
mnemostroma setup
mnemostroma service install   # once: the proxy is one of the services
mnemostroma on
mnemostroma claude on         # changes the settings of Claude Code; start its sessions anew
```

`mnemostroma claude off` puts the settings back, `mnemostroma claude status` shows where you are.

- The proxy opens only connections to `api.anthropic.com`, with a certificate that is valid for that one name and
  trusted by Claude Code alone. Your login passes through its memory and is not stored. Other addresses pass closed.
- If the proxy goes down, the service `mnemostroma-direct` takes its port after 6 seconds and connects Claude Code
  straight to Anthropic, still encrypted. **Nothing is recorded until the proxy is back**; you get a notification.
  If Claude Code loses its connection all the same, run `mnemostroma claude off` and start its sessions anew.
- Programs started by Claude Code use the proxy too; those that call `api.anthropic.com` themselves have to trust
  `~/.mnemostroma/certs/claude-ca.pem`.
- To record one session only, start `mnemo` instead of `claude` and leave `claude on` out.
- To switch recording off or leave folders out, set `claude.capture` or `claude.exclude_directories`.

---

### opencode (history reader)

The daemon records finished exchanges from the history of the local opencode server, by default, without a
proxy or certificate. To switch it off or exclude folders, set `opencode.capture` or
`opencode.exclude_directories` (see [UPGRADE.md](UPGRADE.md)).

---

### IDEs (Cursor, Windsurf, Cline, Zed, Antigravity, Continue…)

All IDEs use the stdio adapter. Multiple IDEs can connect simultaneously — each spawns a ~5 MB adapter process sharing one daemon.

| IDE                 | Config file                    | Status                                                    |
| ------------------- | ------------------------------ | --------------------------------------------------------- |
| **VS Code Copilot** | `~/.config/Code/User/mcp.json` | DONE                                                      |
| **Claude Code**     | `~/.claude/mcp.json`           | DONE                                                      |
| **Antigravity**     | `mcp.json` (project root)      | DONE                                                      |
| **Continue**        | `~/.continue/config.yaml`      | FAILED `env` blocks not supported in v1.2.22 (limitation) |

> **Note on Continue (IDE):** As of v1.2.22, Continue does not support `env` blocks in MCP configurations. This prevents it from correctly using the `NODE_EXTRA_CA_CERTS` variable required for the Mnemostroma passthrough proxy. Use Claude Code or VS Code with standard stdio adapters for the full experience.

**Linux / macOS** — add to your IDE's MCP config:

```json
{
  "mcpServers": {
    "mnemostroma": {
      "command": "/path/to/venv/bin/python3",
      "args": ["-m", "mnemostroma.integration.mcp_stdio_adapter"]
    }
  }
}
```

**Windows** — add to your IDE's MCP config:

```json
{
  "mcpServers": {
    "mnemostroma": {
      "command": "C:\\path\\to\\venv\\Scripts\\python.exe",
      "args": ["-m", "mnemostroma.integration.mcp_stdio_adapter"]
    }
  }
}
```

> Find the path: `pip show mnemostroma` → `Location` → one level up to `bin/` (Linux/macOS) or `Scripts/` (Windows).

---

### claude.ai (memory tools + browser extension)

Connect Mnemostroma to claude.ai web chat — tools available to Claude, conversations captured in real time.

→ **[Setup guide: docs/CLAUDE_AI_SETUP.md](docs/CLAUDE_AI_SETUP.md)**

---

## Logging

Mnemostroma writes local diagnostic logs to `logs.db`.
**Logs never leave your machine.**

`~/.mnemostroma/config.json`:

```json
"logging": {
  "enabled": true,
  "mode": "safe"
}
```

`safe` mode keeps only event types and metadata — no message content.

---

## How it compares

|                      | Mnemostroma            | MemGPT/Letta      | Zep               | Mem0          |
| -------------------- | ---------------------- | ----------------- | ----------------- | ------------- |
| Architecture         | RAM-first sidecar      | LLM-managed pages | Server + Postgres | Cloud API     |
| Retrieval latency    | **~0.2 s**             | ~200ms            | ~100ms            | **1.44s p95** |
| RAM overhead         | ~700 MB, models included | ~2GB+             | ~1GB+             | Cloud         |
| Offline              | **Yes**                | Partial           | No                | No            |
| GPU required         | **No**                 | Yes               | No                | Cloud         |
| Framework dependency | **None**               | LangChain         | LangChain         | SDK           |
| Agent writes memory  | **No (Observer)**      | Yes               | Yes               | Yes           |
| Memory dissolution   | **Gradual (5 layers)** | Binary evict      | TTL               | TTL           |
| Content versioning   | **Yes (diffs)**        | No                | No                | No            |

---

## Philosophy

Memory isn't storage.
Memory is knowing what to remember, when, and how much detail.

Mnemostroma doesn't give your agent a bigger context window.
It gives your agent an actual memory.

---

## Development & Testing

```bash
git clone https://github.com/GG-QandV/mnemostroma.git
cd mnemostroma
pip install -e ".[dev]"
pytest tests/                          # run all 1899 tests
pytest tests/ --ignore=tests/test_memory_layers.py \
              --ignore=tests/test_data_contracts.py  # fast mode (~14s)
```

---

## Contributing & Support

Found a bug? Have an idea?
→ **[Open an issue](https://github.com/GG-QandV/mnemostroma/issues/new/choose)**

Please include your OS, Python version, `mnemostroma status` output, and steps to reproduce.

**Maintenance cadence:** As a solo developer focused on deep work, I process Issues and PRs in weekly batches (usually on weekends). Expect a response within 7 days.

---

## License & Enterprise

**Mnemostroma Core is licensed under the FSL-1.1-MIT**.
Commercial restricted for 2 years (no SaaS competitors), then MIT.

**Mnemostroma Pro (Commercial)**
Cloud Sync, Subconscious Layer (personalized models), Shared Experience, and Team Context Import.

---

*Mnemostroma — the memory layer for AI agents*
*offline · ~700 MB RAM · ~0.2 s · 3500+ tests · v2.7.1*

# [mnemostroma-protocol]

## Memory Protocol (Mnemostroma)

Persistent memory is active. Tools are available via MCP.
Context from previous sessions is injected automatically via <memory_context>.

MANDATORY — session start:
  Read <memory_context> before your first response.
  If empty or stale → call ctx_semantic("current task context")

MANDATORY — when user references any past work, decision, or blocker:
  → ctx_semantic(query)          // meaning-based; for a day pass after/before
  → ctx_anchors(type="decision") // exact decisions, <0.1ms
  → ctx_search(tags)             // tag-based, precise

MANDATORY — session end (any of these: decision made / work continues / blocker found):
  → ctx_bridge()

FORBIDDEN:
  "I don't have context from previous sessions" — without calling ctx_semantic() first
  Skipping ctx_bridge() when a decision or unresolved task exists

You do not write memory. Observer does it silently.
You only read. Reading is not optional.

# [mnemostroma-protocol]-end
