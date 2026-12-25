# SPDX-License-Identifier: FSL-1.1-MIT
"""Durability of the write queue and of stored memory (audit F-03, F-06, F-07, F-09)."""
import asyncio
from types import SimpleNamespace

import aiosqlite
import numpy as np
import pytest

from mnemostroma.memory.session_index import RawObservation, SessionBrief
from mnemostroma.storage.content import compress_content
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.tool_args import ToolArgumentError
from mnemostroma.tools.content import content_get, content_raw, content_search


def raw(text):
    return RawObservation(session_id="s", role="user", text=text)


def brief(sid, vec=None, model="new-model"):
    return SessionBrief(
        session_id=sid, brief=f"brief {sid}", tags=["t"], importance="important",
        score=0.0, resolution=1.0, created_at=1000, embedding=vec,
        embedding_model_version=model,
    )


@pytest.fixture
async def dm(tmp_path):
    db = await init_db(tmp_path / "t.db")
    storage = SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100)
    manager = DatabaseManager(db, SimpleNamespace(storage=storage))
    manager.ctx = SimpleNamespace(metrics={}, log_writer=None)
    manager.path = tmp_path / "t.db"
    yield manager
    if manager._worker_task:
        manager._worker_task.cancel()
    await db.close()


async def on_disk(dm):
    """Committed rows, as another connection sees them."""
    async with aiosqlite.connect(dm.path) as other:
        rows = await other.execute_fetchall("SELECT text FROM raw_observations ORDER BY id")
    return [r[0] for r in rows]


def slow_commit(dm, delay=0.2):
    real = dm.db.commit
    started = asyncio.Event()

    async def commit():
        started.set()
        await asyncio.sleep(delay)
        await real()

    dm.db.commit = commit
    return started


# ── F-06: flush()/sync() must not report a write that has not happened ──────

async def test_flush_includes_item_already_taken_by_worker(dm):
    dm.config.async_flush_interval_sec = 30
    await dm.start()
    dm.queue_write(raw("a"))
    await asyncio.sleep(0.05)  # the worker has moved it into its batch
    assert dm.queue.empty()
    await dm.flush()
    assert await on_disk(dm) == ["a"]


async def test_flush_waits_for_batch_being_written(dm):
    started = slow_commit(dm)
    await dm.start()
    dm.queue_write(raw("a"))
    await asyncio.wait_for(started.wait(), 5)
    await dm.flush()
    assert await on_disk(dm) == ["a"]


async def test_join_returns_only_after_commit(dm):
    slow_commit(dm)
    await dm.start()
    dm.queue_write(raw("a"))
    await asyncio.wait_for(dm.queue.join(), 5)  # what PersistenceLayer.sync() waits for
    assert await on_disk(dm) == ["a"]


async def test_join_does_not_hang_after_flush(dm):
    dm.queue_write(raw("a"))
    dm.queue_write(raw("b"))
    await dm.flush()
    await asyncio.wait_for(dm.queue.join(), 1)


# ── F-07: one bad item must not stop the rest ───────────────────────────────

async def test_bad_item_does_not_block_others(dm):
    bad = brief("bad")
    bad.tags = [object()]  # json.dumps raises TypeError, not an SQLite error
    await dm.start()
    for item in (raw("a"), bad, raw("b")):
        dm.queue_write(item)
    await asyncio.wait_for(dm.queue.join(), 5)
    assert await on_disk(dm) == ["a", "b"]
    assert dm.ctx.metrics["dropped_items"] == 1


async def test_failed_commit_is_reported_and_retried_once(dm):
    real, calls = dm.db.commit, []

    async def commit():
        calls.append(1)
        if len(calls) == 1:
            raise aiosqlite.OperationalError("disk I/O error")
        await real()

    dm.db.commit = commit
    dm.queue_write(raw("a"))
    with pytest.raises(aiosqlite.OperationalError):
        await dm.flush()
    assert await on_disk(dm) == []
    dm.queue_write(raw("b"))
    await dm.flush()
    assert await on_disk(dm) == ["a", "b"]  # kept in order, not duplicated


async def test_stop_does_not_hang_when_final_flush_fails(dm):
    dm.config.async_flush_interval_sec = 30

    async def commit():
        raise aiosqlite.OperationalError("disk full")

    dm.db.commit = commit
    await dm.start()
    dm.queue_write(raw("a"))
    await asyncio.wait_for(dm.stop(), 5)


# ── F-03: a dimension change must not destroy memory ────────────────────────

async def test_stale_vector_is_kept_on_disk_but_not_loaded(dm):
    old = np.ones(768, dtype=np.float16)
    good = np.ones(384, dtype=np.float16)
    await dm._flush_batch([brief("good", good), brief("old", old, model="old-model")])
    await dm.check_embedding_dim(384)

    assert [sid for sid, _ in await dm.get_all_embeddings(384)] == ["good"]
    loaded = {b.session_id: b for b in await dm.get_all_session_briefs()}
    assert loaded["old"].embedding is None
    assert loaded["good"].embedding.shape == (384,)
    assert (await dm.get_session_by_id("old")).embedding is None

    # Consolidation rewrites sessions from RAM: that must not erase the vector either.
    await dm._flush_batch([loaded["old"]])
    query = "SELECT length(embedding), embedding_model_version FROM sessions WHERE session_id = ?"
    assert tuple((await dm.db.execute_fetchall(query, ("old",)))[0]) == (1536, "old-model")

    # Re-embedding replaces both the vector and its model.
    await dm._flush_batch([brief("old", good)])
    assert tuple((await dm.db.execute_fetchall(query, ("old",)))[0]) == (768, "new-model")


# ── F-09: content_search status is data, not SQL ────────────────────────────

@pytest.fixture
async def content_ctx(dm):
    for cid, status, project in (("c1", "active", "p1"), ("c2", "archived", "p1"), ("c3", "active", "p2")):
        await dm.db.execute(
            "INSERT INTO content_blocks (content_id, session_id, content_type, status, project_id) "
            "VALUES (?, 's', 'text', 'active', ?)", (cid, project))
        await dm.db.execute(
            "INSERT INTO content_versions (content_id, version, content_hash, status) VALUES (?, 1, 'h', ?)",
            (cid, status))
    await dm.db.commit()

    async def aencode(_):
        return np.ones(4)

    index = SimpleNamespace(get_current_count=lambda: 3, knn_query=lambda v, k: ([0, 1, 2], None))
    return SimpleNamespace(
        db=dm.db, content_index=index, index_lock=asyncio.Lock(), log_writer=None, metrics={},
        id_to_cid={0: "c1_1", 1: "c2_1", 2: "c3_1"},
        models=SimpleNamespace(content_embedder=SimpleNamespace(aencode=aencode)),
        config=SimpleNamespace(logging=SimpleNamespace(enabled=False)),
    )


@pytest.mark.parametrize("status,project,expected", [
    ("active", None, {"c1", "c3"}),
    ("archived", None, {"c2"}),
    ("all", None, {"c1", "c2", "c3"}),
    ("active", "p1", {"c1"}),
    ("archived", "p2", set()),
])
async def test_content_search_filters(content_ctx, status, project, expected):
    found = await content_search("q", content_ctx, project_id=project, status=status)
    assert {r["content_id"] for r in found} == expected


@pytest.mark.parametrize("status", ["active' OR '1'='1", "x' UNION SELECT 1 --", "", "ALL"])
async def test_content_search_rejects_unknown_status(content_ctx, status):
    with pytest.raises(ToolArgumentError):
        await content_search("q", content_ctx, status=status)
    content_ctx.content_index = None  # checked even when there is nothing to search
    with pytest.raises(ToolArgumentError):
        await content_search("q", content_ctx, status=status)


# ── content versions carry a status; old rows without one use the block's ───

def saved(cid, version=1, text="hello"):
    """The queue items ContentManager.save_content() enqueues."""
    return [
        {"type": "content_block", "content_id": cid, "session_id": "s",
         "content_type": "text", "status": "active"},
        {"type": "content_version", "content_id": cid, "version": version, "content_hash": "h",
         "content_raw": compress_content(text), "content_diff": "", "content_tags": [],
         "why_changed": None, "embedding": b"", "created_at": 1},
    ]


async def test_saved_version_gets_active_status(dm):
    await dm._flush_batch(saved("c"))
    rows = await dm.db.execute_fetchall("SELECT status FROM content_versions")
    assert [r[0] for r in rows] == ["active"]


async def test_explicit_version_status_is_kept(dm):
    block, version = saved("c")
    await dm._flush_batch([block, {**version, "status": "rejected"}])
    rows = await dm.db.execute_fetchall("SELECT status FROM content_versions")
    assert [r[0] for r in rows] == ["rejected"]


async def test_old_version_without_status_uses_block_status(content_ctx):
    db = content_ctx.db
    await db.execute("UPDATE content_versions SET status = NULL, content_raw = ?", (compress_content("text"),))
    await db.execute("UPDATE content_blocks SET status = 'archived' WHERE content_id = 'c2'")
    await db.commit()

    async def found(status):
        return {r["content_id"] for r in await content_search("q", content_ctx, status=status)}

    assert await found("active") == {"c1", "c3"}
    assert await found("archived") == {"c2"}
    assert (await content_get("c1", content_ctx))["version"] == 1
    assert await content_get("c2", content_ctx) is None
    assert await content_raw("c1", content_ctx) == "text"
    assert await content_raw("c1", content_ctx, version=1) == "text"
    assert await content_raw("c2", content_ctx) is None
