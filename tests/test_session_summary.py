# SPDX-License-Identifier: FSL-1.1-MIT
"""The automatic session summary: made for a real session, stored, returned by ctx_bridge."""
import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio

from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.subconscious.dreamer import AutoBridgeWorker
from mnemostroma.tools.admin import ctx_bridge

CONFIG = SimpleNamespace(storage=SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100))
SECRET = "sk-ant-api03-" + "a1B2c3D4" * 6


def brief(sid: str, created_at: int, text: str = "ledger engine") -> SessionBrief:
    return SessionBrief(session_id=sid, brief=text, tags=["ledger"], importance="important",
                        score=0.5, resolution=1.0, created_at=created_at)


@pytest_asyncio.fixture
async def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    db = await init_db(tmp_path / "m.db")
    persistence = PersistenceLayer(DatabaseManager(db, CONFIG))
    yield SimpleNamespace(ram_index={}, anchor_index=None, persistence=persistence, urgency_index={},
                          db_path=str(tmp_path / "m.db"), log_writer=None, config=None, db=db)
    await db.close()


def add(ctx, *briefs):
    ctx.ram_index.update({b.session_id: b for b in briefs})


async def rows(ctx) -> list[tuple]:
    async with ctx.db.execute("SELECT session_id, summary, created_at FROM session_summaries "
                              "ORDER BY session_id") as cur:
        return [tuple(r) for r in await cur.fetchall()]


async def test_newest_session_is_summarised_despite_a_foreign_current_session_file(ctx, tmp_path):
    (tmp_path / ".mnemostroma").mkdir(exist_ok=True)
    (tmp_path / ".mnemostroma" / "current_session").write_text("passthrough-2026-12-25")
    add(ctx, brief("new", 200, "newest work"), brief("old", 100), brief("bridge-300-ab", 300))
    await AutoBridgeWorker(None, ctx)._try_bridge()
    [(sid, summary, _)] = await rows(ctx)
    assert sid == "new" and "newest work" in summary


async def test_nothing_is_stored_without_a_session(ctx):
    await AutoBridgeWorker(None, ctx)._try_bridge()
    assert await rows(ctx) == []


async def test_summary_survives_a_restart_and_ctx_bridge_returns_it(ctx, tmp_path):
    add(ctx, brief("s1", 100, "wrote the parser"))
    await AutoBridgeWorker(None, ctx)._try_bridge()
    db = await init_db(tmp_path / "m.db")
    try:
        ctx.persistence, ctx.ram_index = PersistenceLayer(DatabaseManager(db, CONFIG)), {}
        last = (await ctx_bridge(ctx))["last_session_summary"]
    finally:
        await db.close()
    assert last["session_id"] == "s1" and "wrote the parser" in last["summary"]
    assert last["created_at"] > 0


async def test_ctx_bridge_returns_the_newest_summary(ctx):
    assert "last_session_summary" not in await ctx_bridge(ctx)
    for sid, ts in (("a", 10), ("c", 30), ("b", 20)):
        await ctx.persistence.save_session_summary(sid, f"text {sid}", 1.0, 0, ts)
    assert (await ctx_bridge(ctx))["last_session_summary"]["session_id"] == "c"


async def test_ctx_bridge_works_when_the_summary_cannot_be_read(ctx, caplog):
    await ctx.db.execute("DROP TABLE session_summaries")
    result = await ctx_bridge(ctx)
    assert result["ram_sessions"] == 0 and "last_session_summary" not in result
    assert "not read" in caplog.text


async def test_one_row_per_session_and_the_same_text_keeps_its_time(ctx):
    save = ctx.persistence.save_session_summary
    await save("s", "one", 1.0, 0, 10)
    await save("s", "one", 1.0, 0, 20)
    assert await rows(ctx) == [("s", "one", 10)]
    await save("s", "two", 1.0, 0, 30)
    assert await rows(ctx) == [("s", "two", 30)]


async def test_credentials_are_masked(ctx):
    await ctx.persistence.save_session_summary("s", f"key {SECRET}", 1.0, 0, 1)
    assert SECRET not in (await rows(ctx))[0][1]


async def test_deleting_a_session_deletes_its_summary(ctx):
    await ctx.persistence.save_session_summary("gone", "text", 1.0, 0, 1)
    await ctx.persistence.save_session_summary("kept", "text", 1.0, 0, 1)
    await ctx.persistence._db.delete_session("gone")
    assert [r[0] for r in await rows(ctx)] == ["kept"]


async def test_a_failed_write_is_tried_again(ctx, monkeypatch):
    add(ctx, brief("s", 100))
    worker, real = AutoBridgeWorker(None, ctx), ctx.persistence.save_session_summary

    async def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(ctx.persistence, "save_session_summary", broken)
    with pytest.raises(OSError):
        await worker._try_bridge()
    monkeypatch.setattr(ctx.persistence, "save_session_summary", real)
    await worker._try_bridge()
    assert len(await rows(ctx)) == 1


async def test_cancelling_the_worker_does_not_lose_the_write(ctx, monkeypatch):
    add(ctx, brief("s", 100))
    started, real = asyncio.Event(), ctx.persistence.save_session_summary

    async def slow(*args):
        started.set()
        await asyncio.sleep(0.05)
        await real(*args)

    monkeypatch.setattr(ctx.persistence, "save_session_summary", slow)
    task = asyncio.create_task(AutoBridgeWorker(None, ctx)._try_bridge())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert len(await rows(ctx)) == 1
