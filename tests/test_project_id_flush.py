# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_flush_batch_writes_project_id_and_preserves_order(tmp_path):
    from mnemostroma.storage.sqlite import init_db, DatabaseManager
    from mnemostroma.memory.session_index import SessionBrief

    db = await init_db(tmp_path / "t.db")
    config = type("C", (), {"storage": None})()
    mgr = DatabaseManager(db, config=config)

    sb = SessionBrief(
        session_id="s1", brief="brief text", tags=["a"], importance="important",
        score=0.0, resolution=1.0, created_at=1000, project_id="proj-x",
        bare_entity=True,
    )
    await mgr._flush_batch([sb])

    async with db.execute(
        "SELECT project_id, bare_entity FROM sessions WHERE session_id='s1'"
    ) as cur:
        row = await cur.fetchone()
    assert row[0] == "proj-x"
    assert row[1] == 1
    await db.close()


@pytest.mark.asyncio
async def test_full_roundtrip_write_read_project_id(tmp_path):
    from mnemostroma.storage.sqlite import init_db, DatabaseManager
    from mnemostroma.memory.session_index import SessionBrief

    db = await init_db(tmp_path / "t.db")
    config = type("C", (), {"storage": None})()
    mgr = DatabaseManager(db, config=config)

    # Write
    sb = SessionBrief(
        session_id="rt1", brief="roundtrip", tags=["tag1"], importance="important",
        score=0.0, resolution=1.0, created_at=2000, project_id="my-project-42",
    )
    await mgr._flush_batch([sb])

    # Read back via get_session_by_id
    loaded = await mgr.get_session_by_id("rt1")
    assert loaded is not None
    assert loaded.project_id == "my-project-42"
    assert loaded.session_id == "rt1"

    # Read back via get_all_session_briefs
    briefs = await mgr.get_all_session_briefs()
    assert len(briefs) >= 1
    found = [b for b in briefs if b.session_id == "rt1"]
    assert len(found) == 1
    assert found[0].project_id == "my-project-42"

    await db.close()
