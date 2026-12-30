# SPDX-License-Identifier: FSL-1.1-MIT
"""``mnemostroma principles``: what the memory holds as principles, and a way to lower one.

For the owner in a terminal, on purpose not a tool of the daemon: an agent could call it
and drop a rule. The note itself stays, only its weight changes.
"""
import sqlite3
import time
from pathlib import Path


def _connect(db_path: Path, mode: str) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode={mode}", uri=True)


def show(db_path: Path) -> int:
    db = _connect(db_path, "ro")
    try:
        rows = db.execute("SELECT session_id, created_at, brief FROM sessions WHERE importance = 'principle' "
                          "ORDER BY created_at DESC").fetchall()
    finally:
        db.close()
    if not rows:
        print("No principles.")
    for sid, created_at, brief in rows:
        print(f"{time.strftime('%Y-%m-%d', time.localtime(created_at))}  {sid}\n    {' '.join((brief or '').split())[:160]}")
    return 0


def lower(db_path: Path, session_id: str) -> int:
    from ..cli.commands import get_daemon_status
    if get_daemon_status()["status"] == "running":  # it holds the note in RAM and would write it back
        print("The daemon is running. Stop it first: mnemostroma off")
        return 1
    db = _connect(db_path, "rw")
    try:
        with db:
            changed = db.execute("UPDATE sessions SET importance = 'important' WHERE session_id = ? "
                                 "AND importance = 'principle'", (session_id,)).rowcount
    finally:
        db.close()
    print("No longer a principle; the note stays. Start the daemon: mnemostroma on" if changed
          else f"No principle with the id {session_id}")
    return 0 if changed else 1
