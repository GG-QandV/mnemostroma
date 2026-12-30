#!/usr/bin/env bash
# Mnemostroma update: backup DBs, stop, pull, install into the daemon venv, restart
# only units that were enabled before (the tunnel only if it was already active).
set -uo pipefail # no -e: failures restart previously active units via fail()

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_BIN="$HOME/.mnemostroma/venv/bin"
PYTHON_BIN="$VENV_BIN/python3"
MNEMO_BIN="$VENV_BIN/mnemostroma"

ALL_UNITS=(
    mnemostroma-daemon.service
    mnemostroma-proxy.service
    mnemostroma-watchdog.service
    mnemostroma-ui.service
    mnemostroma-tunnel.service
)

prev_active=()
for unit in "${ALL_UNITS[@]}"; do
    if systemctl --user is-active --quiet "$unit" 2>/dev/null; then
        prev_active+=("$unit")
    fi
done

was_active() {
    local unit="$1" active
    for active in "${prev_active[@]}"; do
        [ "$active" = "$unit" ] && return 0
    done
    return 1
}

fail() {
    echo "❌ Update failed: $1" >&2
    if [ "${#prev_active[@]}" -gt 0 ]; then
        echo "Restarting previously active units: ${prev_active[*]}" >&2
        systemctl --user start "${prev_active[@]}" || true
    fi
    exit 1
}

# Back up databases with the sqlite backup API before replacing any code.
# The source is opened read-only; the live database file is never replaced.
echo "🧹 Phase 0: Backing up databases..."
BACKUP_DIR="$HOME/.mnemostroma/backups/pre-update-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR" || fail "cannot create backup dir $BACKUP_DIR"
for db in mnemostroma.db logs.db; do
    src="$HOME/.mnemostroma/$db"
    if [ -f "$src" ]; then
        "$PYTHON_BIN" -c '
import sqlite3, sys
src_conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst_conn = sqlite3.connect(sys.argv[2])
src_conn.backup(dst_conn)
dst_conn.close()
src_conn.close()
' "$src" "$BACKUP_DIR/$db" || fail "backup of $db failed"
    fi
done
echo "   Backups: $BACKUP_DIR"

echo "🧹 Phase 1: Stopping previously active units..."
if [ "${#prev_active[@]}" -gt 0 ]; then
    systemctl --user stop "${prev_active[@]}" || fail "stopping units failed"
fi
"$PYTHON_BIN" "$REPO_DIR/scripts/clean-zombies.py" || fail "clean-zombies failed"

echo "📥 Phase 2: Syncing code & dependencies..."
if [ -d "$REPO_DIR/.git" ]; then
    git -C "$REPO_DIR" pull || fail "git pull failed"
fi

"$PYTHON_BIN" "$REPO_DIR/scripts/sync_extension.py" || fail "sync_extension failed"

# The daemon runs from ~/.mnemostroma/venv; always install there (never uv/repo venv).
[ -x "$VENV_BIN/pip" ] || fail "pip not found at $VENV_BIN/pip"
"$VENV_BIN/pip" install -e "$REPO_DIR" || fail "pip install failed"

echo "⚙️  Phase 3: Refreshing system services & extensions..."
"$MNEMO_BIN" service install || fail "service install failed"
if was_active mnemostroma-tunnel.service; then
    tunnel_state="$(systemctl --user is-enabled mnemostroma-tunnel.service 2>/dev/null || true)"
    "$MNEMO_BIN" service install --component tunnel || fail "tunnel service install failed"
    # The installer enables autostart; without the owner's earlier consent undo that.
    if [ "$tunnel_state" != "enabled" ]; then
        systemctl --user disable mnemostroma-tunnel.service mnemostroma-tunnel-keepalive.timer \
            || fail "restoring the tunnel autostart setting failed"
    fi
fi
"$MNEMO_BIN" install-extension || fail "install-extension failed"
systemctl --user daemon-reload || fail "daemon-reload failed"

# Never stopped by the update: it keeps Claude Code connected meanwhile.
systemctl --user restart mnemostroma-direct.service || fail "starting the direct line failed"

echo "🚀 Phase 4: Starting enabled units..."
start_set=()
for unit in "${ALL_UNITS[@]}"; do
    if [ "$unit" = "mnemostroma-tunnel.service" ]; then
        # The tunnel exposes the memory: exactly as it was before this update.
        was_active "$unit" || continue
    else
        enabled_state="$(systemctl --user is-enabled "$unit" 2>/dev/null || true)"
        [ "$enabled_state" = "enabled" ] || continue
    fi
    start_set+=("$unit")
done

daemon_started=0
if [ "${#start_set[@]}" -gt 0 ]; then
    systemctl --user start "${start_set[@]}" || fail "starting units failed"
    for unit in "${start_set[@]}"; do
        systemctl --user is-active --quiet "$unit" || fail "$unit did not become active"
        [ "$unit" = "mnemostroma-daemon.service" ] && daemon_started=1
    done
fi

# Wait for the daemon socket only when the daemon was expected to start.
if [ "$daemon_started" = "1" ]; then
    echo "⌛ Waiting for daemon socket..."
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if [ -S "$HOME/.mnemostroma/daemon.sock" ]; then
            echo "   ✓ Socket ready."
            break
        fi
        sleep 1
    done
fi

echo -e "\n✅ Update complete! Final Status:"
"$MNEMO_BIN" status || true
