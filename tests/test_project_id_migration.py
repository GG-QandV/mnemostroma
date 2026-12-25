# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import pytest
import aiosqlite

from mnemostroma.storage.sqlite import check_session_schema


@pytest.mark.asyncio
async def test_migration_adds_project_id_idempotently(tmp_path):
    db_path = tmp_path / "test.db"
    db = await aiosqlite.connect(str(db_path))
    await db.execute(
        "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, created_at INTEGER)"
    )
    await db.commit()

    await check_session_schema(db)
    await check_session_schema(db)  # must not raise on second call

    async with db.execute("PRAGMA table_info(sessions)") as cur:
        cols = {row[1] async for row in cur}
    assert "project_id" in cols

    async with db.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_sessions_project'"
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    await db.close()


@pytest.mark.asyncio
async def test_outbox_project_id_roundtrip(tmp_path):
    from mnemostroma.storage.persistence import PersistenceLayer
    from mnemostroma.storage.sqlite import DatabaseManager, init_db

    db = await init_db(tmp_path / "t.db")
    config = type("C", (), {"storage": None, "db": None})()
    manager = DatabaseManager(db, config=config)
    layer = PersistenceLayer(manager)
    await layer._ensure_outbox()

    row_id = await layer.outbox_put("sess1", "text1", project_id="proj-x")
    pending = await layer.outbox_pending()
    assert len(pending) == 1
    assert pending[0]["project_id"] == "proj-x"
    assert pending[0]["id"] == row_id
    await db.close()
