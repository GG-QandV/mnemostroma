# SPDX-License-Identifier: FSL-1.1-MIT
"""Recompute vectors made by another embedding model.

After the embedder in models_manifest.json changes, the stored vectors are ignored or
not comparable and the daemon logs ``reembed_required``. The texts are still there:

    mnemostroma off
    python -m mnemostroma.tools.reembed --dry-run
    python -m mnemostroma.tools.reembed

A copy of the database is made first. Every row is committed on its own, so an
interrupted run is continued by starting it again.
"""
import argparse
import asyncio
import logging
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

from ..config import Config
from ..core import ModelRegistry
from ..models.embedding_utils import aencode_chunks, chunk_content, embed_session_text
from ..observer.utils import without_speaker_labels
from ..storage.content import decompress_content
from ..storage.sqlite import DatabaseManager, init_db

logger = logging.getLogger("mnemostroma.reembed")

_STALE = "(embedding IS NULL OR length(embedding) != ? OR embedding_model_version IS NOT ?)"


async def reembed(dm: DatabaseManager, models: Any, dry_run: bool = False) -> dict[str, int]:
    """Re-embed stale sessions and content versions; returns how many of each."""
    db, key, embedder = dm.db, dm._embedding_model_key, models.embedder
    stale = (embedder.dim * 2, key)  # float16

    sessions = await db.execute_fetchall(
        f"SELECT session_id FROM sessions WHERE {_STALE} ORDER BY created_at DESC", stale
    )
    versions = await db.execute_fetchall(
        f"SELECT content_id, version FROM content_versions "
        f"WHERE content_raw IS NOT NULL AND {_STALE}", stale
    )
    done = {"sessions": len(sessions), "content": len(versions), "without_text": 0}
    if dry_run:
        return done

    for n, (sid,) in enumerate(sessions, 1):
        (full, brief), = await db.execute_fetchall(
            "SELECT content_full, brief FROM sessions WHERE session_id = ?", (sid,)
        )
        text = without_speaker_labels((full or brief or "").strip()).strip()
        if not text:
            done["sessions"] -= 1
            done["without_text"] += 1
            continue
        vector, chunks, _ = await embed_session_text(embedder, text)
        await db.execute(
            "UPDATE sessions SET embedding = ?, embedding_model_version = ? WHERE session_id = ?",
            (vector.astype(np.float16).tobytes(), key, sid),
        )
        await dm.save_chunk_vectors(sid, chunks, embedder.dim, key)  # commits
        if n % 100 == 0:
            print(f"  {n}/{len(sessions)} sessions", flush=True)

    content_embedder = models.content_embedder
    for cid, version in versions:
        (raw, ctype), = await db.execute_fetchall(
            "SELECT v.content_raw, b.content_type FROM content_versions v "
            "LEFT JOIN content_blocks b USING (content_id) WHERE v.content_id = ? AND v.version = ?",
            (cid, version),
        )
        chunks = chunk_content(
            decompress_content(raw), ctype or "text",
            tokenizer=getattr(content_embedder, "tokenizer", None),
        )
        vector = await aencode_chunks(content_embedder, chunks)
        await db.execute(
            "UPDATE content_versions SET embedding = ?, embedding_model_version = ? "
            "WHERE content_id = ? AND version = ?",
            (vector.astype(np.float16).tobytes(), key, cid, version),
        )
        await db.commit()

    await dm._register_embedding_model(key)
    return done


def backup_database(db_path: Path, label: str) -> Path:
    """Copy the database next to the daemon's own backups and verify the copy."""
    target = db_path.parent / "backups" / f"pre-{label}-{time.strftime('%Y%m%d-%H%M%S')}.db"
    target.parent.mkdir(exist_ok=True)
    with sqlite3.connect(db_path) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError(f"backup is damaged: {target}")
    return target


async def _run(data_dir: Path, dry_run: bool) -> dict[str, int]:
    config = Config.load(data_dir / "config.json")
    db = await init_db(data_dir / "mnemostroma.db", config=config)
    try:
        models = ModelRegistry(config=config, model_dir=data_dir / "models")
        return await reembed(DatabaseManager(db, config), models, dry_run)
    finally:
        await db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mnemostroma.tools.reembed")
    parser.add_argument("--dry-run", action="store_true", help="only count stale vectors")
    args = parser.parse_args(argv)

    data_dir = Path.home() / ".mnemostroma"
    db_path = data_dir / "mnemostroma.db"
    if not db_path.exists():
        print(f"No database at {db_path}")
        return 1

    from ..cli.commands import get_daemon_status
    if not args.dry_run:
        if get_daemon_status()["status"] == "running":
            print("The daemon is running. Stop it first: mnemostroma off")
            return 1
        print(f"Backup: {backup_database(db_path, "reembed")}")

    done = asyncio.run(_run(data_dir, args.dry_run))
    print(
        f"{'To re-embed' if args.dry_run else 'Re-embedded'}: {done['sessions']} sessions, "
        f"{done['content']} content versions; skipped without text: {done['without_text']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
