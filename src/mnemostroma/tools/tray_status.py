# SPDX-License-Identifier: FSL-1.1-MIT
"""Daemon status shared by the tray implementations."""
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

import psutil

from mnemostroma.core.proc_match import is_daemon_cmdline

_ST_PROCESSING = "processing"
_ST_CONNECTED = "connected"
_ST_IDLE = "idle"
_ST_WARNING = "warning"
_ST_ERROR = "error"


def daemon_alive(data_dir: Path | None = None) -> bool:
    """True if daemon.pid names a daemon process or the daemon answers its socket."""
    data_dir = data_dir or Path.home() / ".mnemostroma"
    try:
        pid = int((data_dir / "daemon.pid").read_text(encoding="utf-8").strip())
        proc = psutil.Process(pid)
        if proc.status() != psutil.STATUS_ZOMBIE and is_daemon_cmdline(proc.cmdline()):
            return True
    except (OSError, ValueError, psutil.Error):
        pass  # no usable pid file: the socket decides

    # A daemon started as `mnemostroma run` or as a Windows service has another argv.
    if sys.platform == "win32":
        try:
            return "mnemostroma" in os.listdir("\\\\.\\pipe\\")
        except OSError:
            return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(str(data_dir / "daemon.sock"))
        return True
    except OSError:
        return False


def detect_status(db_path: Path) -> str:
    """Return the current status: is the daemon alive, then what logs.db says."""
    if not daemon_alive():
        return _ST_ERROR
    if not db_path.exists():
        return _ST_IDLE

    try:
        conn = sqlite3.connect(str(db_path), timeout=2)
        now_ms = int(time.time() * 1000)

        # Last any event
        row = conn.execute(
            "SELECT ts, level FROM onnx_logs ORDER BY ts DESC LIMIT 1"
        ).fetchone()

        if row is None:
            conn.close()
            return _ST_IDLE

        last_ts, _ = row
        secs_ago = (now_ms - last_ts) / 1000

        # Errors in last 60s
        errors = conn.execute(
            "SELECT COUNT(*) FROM onnx_logs WHERE level='ERROR' AND ts > ?",
            (now_ms - 60_000,)
        ).fetchone()[0]

        # Warnings in last 60s
        warnings = conn.execute(
            "SELECT COUNT(*) FROM onnx_logs WHERE level='WARNING' AND ts > ?",
            (now_ms - 60_000,)
        ).fetchone()[0]

        conn.close()

        if errors:
            return _ST_ERROR
        if warnings:
            return _ST_WARNING
        if secs_ago < 5:
            return _ST_PROCESSING
        if secs_ago < 30:
            return _ST_CONNECTED
        return _ST_IDLE

    except Exception:
        return _ST_ERROR
