#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────
# install.sh — установка launchd агента мнемостромы на macOS
# Использование: bash scripts/macos/install.sh
# ─────────────────────────────────────────────────────────────────────
set -euo pipefail

INSTALL_MODE="github"
if [[ "${1:-}" == "--local" ]]; then
    INSTALL_MODE="local"
    echo "⚡ Local editable mode enabled."
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$(dirname "$SCRIPT_DIR")")"

VENV_DIR="${HOME}/.mnemostroma/venv"
VENV_BIN="${VENV_DIR}/bin"

echo "Installing Mnemostroma on macOS..."

# 1. Setup VENV and Install
if [ ! -f "${VENV_BIN}/python3" ]; then
    echo "  Creating virtual environment..."
    PYTHON_CMD=""
    # onnxruntime: no packages for 3.15, and none for 3.14 on Intel Macs
    LIMIT=15
    if [ "$(uname -m)" = "x86_64" ]; then LIMIT=14; fi
    for candidate in python3.13 python3.12 python3.14 python3; do
        if "$candidate" -c 'import sys; sys.exit(not (3, 12) <= sys.version_info < (3, int(sys.argv[1])))' "$LIMIT" 2>/dev/null; then
            PYTHON_CMD="$candidate"
            break
        fi
    done
    if [ -z "$PYTHON_CMD" ]; then
        echo "ERROR: Python 3.12 or 3.13 is required (3.14 only on Apple Silicon): brew install python@3.13" >&2
        exit 1
    fi
    "$PYTHON_CMD" -m venv "${VENV_DIR}"
fi

if [ "$INSTALL_MODE" == "local" ]; then
    echo "  Installing from local source..."
    "${VENV_BIN}/pip" install -e "${REPO_ROOT}[all]"
else
    echo "  Installing from GitHub..."
    "${VENV_BIN}/pip" install --quiet --upgrade "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git"
fi

# 2. Config, models and certificates
"${VENV_BIN}/mnemostroma" setup

# 3. Autostart at login: daemon, proxy, watchdog
"${VENV_BIN}/mnemostroma" service install

echo ""
echo "Management:"
echo "  ${VENV_BIN}/mnemostroma on | off | status"
echo ""
echo "Logs:"
echo "  tail -f ~/.mnemostroma/daemon.log"
echo "  tail -f ~/.mnemostroma/proxy.log"
echo "  tail -f ~/.mnemostroma/watchdog.log"

# ── Optional: External Access via Tunnel ───────────────────────────────────
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "External MCP Access (optional)"
echo "  Enables claude.ai / ChatGPT / Perplexity / Grok to reach"
echo "  your local Mnemostroma via the OAuth tunnel adapter."
echo ""
VENV_BIN="$HOME/.mnemostroma/venv/bin"
read -rp "Set up external access now? [y/N]: " _TUNNEL_CHOICE
# bash 3.2 (macOS default) lacks lowercase expansion; use tr instead.
_TUNNEL_CHOICE_LOWER=$(printf '%s' "$_TUNNEL_CHOICE" | tr '[:upper:]' '[:lower:]')
if [[ "$_TUNNEL_CHOICE_LOWER" == "y" ]]; then
    echo "Run the tunnel manually (it is never started implicitly):"
    echo "  $VENV_BIN/mnemostroma tunnel start"
else
    echo "Skipped. Run '$VENV_BIN/mnemostroma tunnel start' any time to add external access."
fi

echo ""
echo "📢 IMPORTANT NEXT STEP:"
echo "To capture chat sessions from Claude, Perplexity, ChatGPT, Gemini, etc. into Mnemostroma,"
echo "you MUST load the Mnemostroma browser extension into your browser."
echo "Read the easy setup guide:"
echo "👉 src/extension/docs/INSTALL.md"
echo ""
