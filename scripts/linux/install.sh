#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────
# linux/install.sh — thin wrapper (R-04 refactor, 2026-05-03)
#
# Previously contained full systemd unit installation logic via sed.
# That logic is now owned by `mnemostroma service install` (Python,
# idempotent, package-data backed) per Phase 2/3 of installer roadmap.
#
# This file is preserved for backward compatibility with any scripts
# that call it directly. It delegates to the CLI immediately.
#
# Usage: bash scripts/linux/install.sh
# ─────────────────────────────────────────────────────────────────────
set -euo pipefail

VENV_BIN="$HOME/.mnemostroma/venv/bin"

if [ ! -f "$VENV_BIN/mnemostroma" ]; then
    echo "❌ mnemostroma not found at $VENV_BIN/mnemostroma"
    echo "   Run install-daemon.sh first: bash scripts/install-daemon.sh"
    exit 1
fi

echo "Delegating to mnemostroma service install..."
"$VENV_BIN/mnemostroma" service install

# ── Optional: Remote Access via Cloudflare Tunnel ─────────────────────────
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "Remote MCP Access (optional)"
echo "  Enables claude.ai / ChatGPT / Perplexity / Grok to reach"
echo "  your local Mnemostroma via a secure Cloudflare Tunnel."
echo ""
echo "  To start the tunnel and OAuth adapter, run:"
echo "    mnemostroma tunnel start"
echo ""
echo "  To register the tunnel as an autostart service, run:"
echo "    mnemostroma service install --component tunnel"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

echo ""
echo "📢 IMPORTANT NEXT STEP:"
echo "To capture chat sessions from Claude, Perplexity, ChatGPT, Gemini, etc. into Mnemostroma,"
echo "you MUST load the Mnemostroma browser extension into your browser."
echo "Read the easy setup guide:"
echo "👉 src/extension/docs/INSTALL.md"
echo ""
