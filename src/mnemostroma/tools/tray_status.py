# SPDX-License-Identifier: FSL-1.1-MIT
"""Daemon status, labels and colours shared by the tray implementations."""
import json
import os
import socket
import sys
from pathlib import Path

import psutil

from mnemostroma.core.instance_lock import InstanceLock
from mnemostroma.core.proc_match import is_daemon_cmdline

ST_PROCESSING = "processing"
ST_CONNECTED = "connected"
ST_IDLE = "idle"
ST_WARNING = "warning"
ST_ERROR = "error"
ST_OFFLINE = "offline"

COLOURS = {
    ST_PROCESSING: "#66BB6A",  # green  — a request in the last 5 s
    ST_CONNECTED: "#00ACC1",   # teal   — a request in the last 30 s
    ST_IDLE: "#4A90D9",        # blue   — waiting
    ST_WARNING: "#FFC107",     # yellow — warnings in the last minute
    ST_ERROR: "#FB8C00",       # orange — errors in the last minute, the daemon works
    ST_OFFLINE: "#E53935",     # red    — the daemon does not run
}

LABELS = {
    ST_PROCESSING: "Mnemostroma: Active / Processing",
    ST_CONNECTED: "Mnemostroma: Recent Activity",
    ST_IDLE: "Mnemostroma: Ready / Waiting",
    ST_WARNING: "Mnemostroma: Running, warnings in the last minute",
    ST_ERROR: "Mnemostroma: Running, errors in the last minute",
    ST_OFFLINE: "Mnemostroma: Offline",
}

_REPLY_TIMEOUT_SEC = 2.0


def tray_lock() -> InstanceLock:
    """Held by the only tray of this user."""
    return InstanceLock(Path.home() / ".mnemostroma" / "tray.lock")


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


def ask_daemon(data_dir: Path | None = None) -> dict | None:
    """What the daemon says about itself; None if it is silent, busy or too old to know."""
    request = json.dumps({"id": 1, "tool": "daemon_status", "args": {}}).encode() + b"\n"
    try:
        if sys.platform == "win32":
            with open(r"\\.\pipe\mnemostroma", "r+b", buffering=0) as pipe:
                pipe.write(request)
                line = pipe.read(4096)
        else:
            path = (data_dir or Path.home() / ".mnemostroma") / "daemon.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(_REPLY_TIMEOUT_SEC)
                sock.connect(str(path))
                sock.sendall(request)
                with sock.makefile("rb") as reader:
                    line = reader.readline(4096)
        result = json.loads(line).get("result")
    except (OSError, ValueError, AttributeError):
        return None
    return result if isinstance(result, dict) else None


def detect_status(db_path: Path | None = None) -> str:
    """Is the daemon alive, then what it says about itself. May block for about 2 s.

    ``db_path`` is accepted for old callers: logs.db is empty in released builds.
    """
    if not daemon_alive():
        return ST_OFFLINE
    status = ask_daemon()
    if status is None:
        return ST_IDLE
    if status.get("errors"):
        return ST_ERROR
    if status.get("warnings"):
        return ST_WARNING
    idle = status.get("idle_sec")
    if idle is not None and idle < 5:
        return ST_PROCESSING
    if idle is not None and idle < 30:
        return ST_CONNECTED
    return ST_IDLE
