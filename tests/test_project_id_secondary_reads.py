# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_list_sessions_by_score_returns_project_id(tmp_path):
    from mnemostroma.storage.sqlite import init_db, DatabaseManager
    from mnemostroma.memory.session_index import SessionBrief

    db = await init_db(tmp_path / "t.db")
    mgr = DatabaseManager(db, config=type("C", (), {"storage": None})())
    sb = SessionBrief(
        session_id="s1", brief="b", tags=[], importance="important",
        score=0.0, resolution=1.0, created_at=1000, project_id="proj-y",
        implicit_score=0.9,
    )
    await mgr._flush_batch([sb])

    results = await mgr.list_sessions_by_score(limit=10)
    assert results[0].project_id == "proj-y"
    await db.close()


@pytest.mark.asyncio
async def test_find_sessions_by_flags_returns_project_id(tmp_path):
    from mnemostroma.storage.sqlite import init_db, DatabaseManager
    from mnemostroma.memory.session_index import SessionBrief

    db = await init_db(tmp_path / "t.db")
    mgr = DatabaseManager(db, config=type("C", (), {"storage": None})())
    sb = SessionBrief(
        session_id="s2", brief="b", tags=[], importance="critical",
        score=0.0, resolution=1.0, created_at=1000, project_id="proj-z",
    )
    await mgr._flush_batch([sb])

    results = await mgr.find_sessions_by_flags(importance="critical", limit=10)
    assert len(results) == 1
    assert results[0].project_id == "proj-z"
    await db.close()
