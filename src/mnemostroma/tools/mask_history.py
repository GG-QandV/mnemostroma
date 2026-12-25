# SPDX-License-Identifier: FSL-1.1-MIT
"""Mask credentials in what was stored before masking existed.

    python -m mnemostroma.tools.mask_history --dry-run   # count only, the daemon may run
    python -m mnemostroma.tools.mask_history             # the daemon must be stopped

New records are masked on the way in (core/redact.py). The databases are backed up first;
that backup and all earlier ones still hold the old text and are left to the owner.
"""
import argparse
import sqlite3
import sys
from pathlib import Path

from ..core.redact import mask_secrets
from ..storage.content import compress_content, decompress_content
from .reembed import backup_database

_DATABASES = ("mnemostroma.db", "logs.db")


def _text_columns(db: sqlite3.Connection) -> list[tuple[str, str]]:
    """(table, column) of free text; keys and the derived word index are left out."""
    found = []
    tables = db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND sql NOT LIKE '%WITHOUT ROWID%' "
        "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'session_words%'"
    ).fetchall()
    for (table,) in tables:
        for _, column, kind, _, _, key in db.execute(f'PRAGMA table_info("{table}")'):
            is_text = kind.upper() in ("TEXT", "JSON", "") or column == "content_raw"
            if is_text and not key and not column.endswith("_id"):
                found.append((table, column))
    return found


def _masked(value: object, column: str) -> object | None:
    """The value without credentials, or None if there is nothing to change."""
    if column == "content_raw" and isinstance(value, bytes):
        text = decompress_content(value)
        clean = mask_secrets(text)
        return None if clean == text else compress_content(clean)
    if not isinstance(value, str):
        return None
    clean = mask_secrets(value)
    return None if clean == value else clean


def mask_database(path: Path, dry_run: bool) -> dict[str, int]:
    """Changed rows per table.column; all of them or none."""
    db = sqlite3.connect(f"{path.as_uri()}?mode={'ro' if dry_run else 'rw'}", uri=True)
    counts: dict[str, int] = {}
    try:
        if not dry_run:
            db.execute("PRAGMA secure_delete = ON")  # overwrite the old text in free pages too
        with db:
            for table, column in _text_columns(db):
                changes = []
                for rowid, value in db.execute(f'SELECT rowid, "{column}" FROM "{table}"'):
                    try:
                        clean = _masked(value, column)
                    except Exception as e:  # one damaged block must not stop the rest
                        print(f"  {table}.{column} row {rowid} is unreadable: {type(e).__name__}")
                        continue
                    if clean is not None:
                        changes.append((clean, rowid))
                if changes:
                    counts[f"{table}.{column}"] = len(changes)
                    if not dry_run:
                        db.executemany(f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?', changes)
        if not dry_run and counts:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'session_words'").fetchone():
                db.execute("INSERT INTO session_words(session_words) VALUES ('optimize')")
                db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mnemostroma.tools.mask_history")
    parser.add_argument("--dry-run", action="store_true", help="only count, change nothing")
    args = parser.parse_args(argv)
    data_dir = Path.home() / ".mnemostroma"

    from ..cli.commands import get_daemon_status
    if not args.dry_run and get_daemon_status()["status"] == "running":
        print("The daemon is running. Stop it first: mnemostroma off")
        return 1

    paths = [data_dir / name for name in _DATABASES if (data_dir / name).exists()]
    if not args.dry_run:
        for path in paths:
            print(f"Backup: {backup_database(path, f'mask-{path.stem}')}")
    for path in paths:
        counts = mask_database(path, args.dry_run)
        print(f"{path.name}: {sum(counts.values())} {'to mask' if args.dry_run else 'masked'}")
        for where, n in counts.items():
            print(f"  {where}: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
