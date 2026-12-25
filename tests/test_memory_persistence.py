# SPDX-License-Identifier: FSL-1.1-MIT
"""Persistence of usage counters, expiry flush, shutdown order, hydration (F-04..F-16)."""
import asyncio
import dataclasses
import logging
import time
from types import SimpleNamespace

import aiosqlite
import numpy as np
import pytest

from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.feedback.implicit import record_signal
from mnemostroma.memory.consolidation import ConsolidationWorker
from mnemostroma.memory.hnsw import init_content_index, init_session_index
from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.observer.steps.base import IOEvent, PipelineContext
from mnemostroma.observer.steps.persist_step import PersistStep
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.subconscious.anchor import Anchor
from mnemostroma.subconscious.dreamer import Dreamer


def brief(sid, created_at=1000, **kw):
    return SessionBrief(session_id=sid, brief=f"brief {sid}", tags=["t"],
                        importance=kw.pop("importance", "important"), score=0.0,
                        resolution=1.0, created_at=created_at, **kw)


@pytest.fixture
async def env(tmp_path):
    path = tmp_path / "t.db"
    config = Config.load("config.json")
    db = await init_db(path, config=config)
    dm = DatabaseManager(db, config)
    layer = PersistenceLayer(dm)
    ctx = SystemContext(config=config, db=db, persistence=layer,
                        models=SimpleNamespace(embedder=None))
    ctx.session_index = init_session_index(config)
    ctx.content_index = init_content_index(config)
    dm.ctx = ctx
    dm.path = path
    yield SimpleNamespace(config=config, db=db, dm=dm, layer=layer, ctx=ctx, path=path)
    task = dm._worker_task
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await db.close()


def set_experience(ctx, **kw):
    object.__setattr__(ctx.config, "experience",
                       dataclasses.replace(ctx.config.experience, **kw))


def tune_config(ctx, **exp):
    set_experience(ctx, **exp)
    object.__setattr__(ctx.config, "precision_guard",
                       dataclasses.replace(ctx.config.precision_guard, enabled=False))
    object.__setattr__(ctx.config, "anchor_decay",
                       dataclasses.replace(ctx.config.anchor_decay, enabled=False))
    object.__setattr__(ctx.config, "feedback",
                       dataclasses.replace(ctx.config.feedback, recalibration_enabled=False))


async def drain_created_tasks():
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ── F-04: model change never deletes, reports pending ─────────────────────

async def test_changed_model_keeps_sessions_and_content(env):
    dm = env.dm
    assert await dm.check_embedding_model("old-model") is False  # empty DB registers
    await dm._flush_batch([brief("s1", embedding=np.ones(4, dtype=np.float16),
                                  embedding_model_version="old-model")])
    await dm.db.execute(
        "INSERT INTO content_blocks (content_id, session_id) VALUES ('c1', 's1')")
    await dm.db.execute(
        "INSERT INTO content_versions (content_id, version, content_hash) VALUES ('c1', 1, 'h')")
    await dm.db.commit()

    assert await dm.check_embedding_model("new-model") is True
    assert env.ctx.metrics["embedding_migration_pending"] is True
    assert (await dm.db.execute_fetchall("SELECT COUNT(*) FROM sessions"))[0][0] == 1
    assert (await dm.db.execute_fetchall("SELECT COUNT(*) FROM content_blocks"))[0][0] == 1
    assert (await dm.db.execute_fetchall("SELECT COUNT(*) FROM content_versions"))[0][0] == 1
    current = await dm.db.execute_fetchall(
        "SELECT model_key FROM embedding_model_registry WHERE is_current = 1")
    assert [r[0] for r in current] == ["old-model"]  # new model not registered
    assert await dm.check_embedding_model("new-model") is True  # still pending


async def test_empty_db_registers_model(env):
    assert await env.dm.check_embedding_model("new-model") is False
    rows = await env.dm.db.execute_fetchall(
        "SELECT model_key FROM embedding_model_registry WHERE is_current = 1")
    assert [r[0] for r in rows] == ["new-model"]
    assert not env.ctx.metrics.get("embedding_migration_pending")


# ── F-08: usage counters survive round trips and later upserts ────────────

async def test_record_signal_fills_counters_and_all_readers_see_them(env):
    sb = brief("s1")
    env.ctx.ram_index["s1"] = sb
    before = int(time.time())
    await record_signal("s1", "USE", env.ctx)
    await record_signal("s1", "DEEP_USE", env.ctx)
    await record_signal("s1", "IGNORE", env.ctx)   # not a use
    await record_signal("s1", "REVISIT", env.ctx)
    after = int(time.time())
    assert (sb.use_count, sb.deep_use_count) == (3, 1)
    assert before <= sb.last_use_ts <= after
    await env.dm.flush()

    readers = [
        await env.dm.get_session_by_id("s1"),
        {b.session_id: b for b in await env.dm.get_all_session_briefs()}["s1"],
        {b.session_id: b for b in await env.dm.list_sessions_by_score()}["s1"],
        {b.session_id: b for b in await env.dm.find_sessions_by_flags()}["s1"],
    ]
    for got in readers:
        assert (got.use_count, got.deep_use_count, got.last_use_ts) == (3, 1, sb.last_use_ts), got


async def test_upsert_never_lowers_counters_and_null_last_use_keeps_known(env):
    dm = env.dm
    await dm._flush_batch([brief("s1", use_count=3, deep_use_count=1, last_use_ts=500)])
    await dm._flush_batch([brief("s1", use_count=1, deep_use_count=0, last_use_ts=None)])
    got = await dm.get_session_by_id("s1")
    assert (got.use_count, got.deep_use_count, got.last_use_ts) == (3, 1, 500)
    await dm._flush_batch([brief("s1", use_count=1, deep_use_count=0, last_use_ts=300)])
    got = await dm.get_session_by_id("s1")
    assert (got.use_count, got.deep_use_count, got.last_use_ts) == (3, 1, 500)

    await dm._flush_batch([brief("s2", use_count=2, deep_use_count=0, last_use_ts=None)])
    await dm._flush_batch([brief("s2", use_count=5, deep_use_count=2, last_use_ts=700)])
    got = await dm.get_session_by_id("s2")  # known new-side value wins over stored NULL
    assert (got.use_count, got.deep_use_count, got.last_use_ts) == (5, 2, 700)


def patch_persist(monkeypatch):
    import mnemostroma.observer.steps.persist_step as mod
    monkeypatch.setattr(mod, "compress_text", lambda text, ents: ("brief text", ["tagx"]))

    async def tuner(sb, ctx):
        return sb
    monkeypatch.setattr(mod, "tuner_check", tuner)


async def run_persist(env, sid, ts):
    pctx = PipelineContext(event=IOEvent(text=f"hello from {sid}", session_id=sid), ctx=env.ctx)
    pctx.importance = "important"
    pctx.mark_result = None
    pctx.metadata["created_at"] = ts
    return await PersistStep().run(pctx)


async def test_persist_step_keeps_counters_from_ram(env, monkeypatch):
    patch_persist(monkeypatch)
    tune_config(env.ctx, process_vec_enabled=False)
    prev = brief("s1", use_count=5, deep_use_count=2, last_use_ts=1234, implicit_score=0.83)
    env.ctx.ram_index["s1"] = prev

    pctx = await run_persist(env, "s1", 2000)
    assert (pctx.sb.use_count, pctx.sb.deep_use_count, pctx.sb.last_use_ts) == (5, 2, 1234)
    assert pctx.sb.implicit_score == 0.83
    await env.dm.flush()
    got = await env.dm.get_session_by_id("s1")
    assert (got.use_count, got.deep_use_count, got.last_use_ts, got.implicit_score) == (5, 2, 1234, 0.83)


async def test_persist_step_keeps_counters_from_disk_when_evicted(env, monkeypatch):
    patch_persist(monkeypatch)
    tune_config(env.ctx, process_vec_enabled=False)
    await env.dm._flush_batch([brief("s1", use_count=7, deep_use_count=3,
                                      last_use_ts=999, implicit_score=0.71)])
    env.ctx.sid_to_id["s1"] = 0  # evicted from RAM, label survived

    pctx = await run_persist(env, "s1", 2000)
    assert (pctx.sb.use_count, pctx.sb.deep_use_count, pctx.sb.last_use_ts) == (7, 3, 999)
    assert pctx.sb.implicit_score == 0.71
    await env.dm.flush()
    got = await env.dm.get_session_by_id("s1")
    assert (got.use_count, got.deep_use_count, got.last_use_ts) == (7, 3, 999)


# ── F-13: Conductor.stop flushes sessions enqueued while stopping ─────────

async def test_conductor_stop_flushes_late_enqueues(env):
    from mnemostroma.conductor import Conductor

    class LateWriter:
        def __init__(self, sid):
            self.sid = sid

        async def stop(self):
            env.layer.enqueue_session(brief(self.sid))

    await env.dm.start()
    cond = Conductor()
    env.ctx.dissolver = LateWriter("from_dissolver")
    env.ctx.consolidation = LateWriter("from_consolidation")
    cond._dreamer_task = LateWriter("from_dreamer")
    cond.ctx = env.ctx
    env.ctx.db = None  # keep the file connection for verification after stop
    await cond.stop()

    async with aiosqlite.connect(env.path) as other:
        rows = await other.execute_fetchall("SELECT session_id FROM sessions ORDER BY session_id")
    assert [r[0] for r in rows] == ["from_consolidation", "from_dissolver", "from_dreamer"]


# ── F-14: consolidation expiry flush is isolated and only for new expiries ─

class FakeDissolver:
    def __init__(self):
        self.called = False

    async def check_and_evict(self):
        self.called = True


def expired_brief(sid, already=False):
    sb = brief(sid, created_at=int(time.time()) - 10, deadline_ts=int(time.time()) - 5)
    sb.urgency_expired = already
    return sb


def tune_consolidation(env):
    tune_config(env.ctx, process_vec_enabled=False)
    object.__setattr__(env.ctx.config, "experience",
                       dataclasses.replace(env.ctx.config.experience, layer_enabled=False))


async def test_consolidate_only_newly_expired_flushes_and_persists(env):
    tune_consolidation(env)
    env.ctx.dissolver = FakeDissolver()
    env.ctx.ram_index["old"] = expired_brief("old", already=True)
    worker = ConsolidationWorker(env.ctx)
    await worker.consolidate()
    assert await env.dm.get_session_by_id("old") is None  # queued, no immediate flush
    assert env.ctx.dissolver.called

    env.ctx.ram_index["new"] = expired_brief("new")
    await worker.consolidate()
    got = await env.dm.get_session_by_id("new")
    assert got is not None and got.urgency_expired is True  # expired state on disk


async def test_consolidate_failing_flush_logs_and_continues(env, monkeypatch, caplog):
    tune_consolidation(env)
    env.ctx.dissolver = FakeDissolver()
    env.ctx.ram_index["new"] = expired_brief("new")

    async def boom():
        raise RuntimeError("disk full")
    monkeypatch.setattr(env.layer, "flush", boom)
    with caplog.at_level(logging.ERROR, logger="mnemostroma.consolidation"):
        await ConsolidationWorker(env.ctx).consolidate()
    assert "Urgency flush failed" in caplog.text
    assert env.ctx.dissolver.called


async def test_consolidate_unverified_flush_logs_and_continues(env, monkeypatch, caplog):
    tune_consolidation(env)
    env.ctx.dissolver = FakeDissolver()
    env.ctx.ram_index["new"] = expired_brief("new")

    async def noop():
        return None

    async def unverified(sid):
        return SimpleNamespace(urgency_expired=False)
    monkeypatch.setattr(env.layer, "flush", noop)
    monkeypatch.setattr(env.layer, "get_session_by_id", unverified)
    with caplog.at_level(logging.ERROR, logger="mnemostroma.consolidation"):
        await ConsolidationWorker(env.ctx).consolidate()
    assert "Urgency flush failed for new" in caplog.text
    assert env.ctx.dissolver.called


# ── F-15: step_logs cap and dreamer idle flush drop the truly idle ────────

async def test_persist_step_cap_drops_least_recently_active(env, monkeypatch):
    patch_persist(monkeypatch)
    tune_config(env.ctx, process_vec_enabled=True, step_log_sessions_cap=2,
                process_vec_step_flush_every_n=2)

    await run_persist(env, "A", 1000)
    await run_persist(env, "B", 1010)
    await run_persist(env, "A", 1020)  # second A flushes its log to disk and becomes newest
    await drain_created_tasks()
    assert env.ctx.step_logs["A"] == []

    await run_persist(env, "C", 1030)  # at cap: B is least recently active
    await drain_created_tasks()
    assert "B" not in env.ctx.step_logs and "B" not in env.ctx.step_counters
    assert "A" in env.ctx.step_logs and env.ctx.step_logs["A"] == []
    assert len(env.ctx.step_logs["C"]) == 1
    assert [s["ts"] for s in await env.dm.load_session_steps("B")] == [1010]
    assert [s["ts"] for s in await env.dm.load_session_steps("A")] == [1000, 1020]


async def test_dreamer_idle_flush_keeps_just_flushed_active(env):
    tune_config(env.ctx, process_vec_enabled=True, closure_idle_sec=3600)
    now = int(time.time())
    await env.layer.insert_session_steps(
        [{"session_id": "active", "msg_index": 1, "ts": now, "importance": "important",
          "tags": ["t"], "outcome": None}])
    env.ctx.step_logs = {
        "active": [],  # just flushed: disk holds a recent step
        "idle": [{"session_id": "idle", "msg_index": 1, "ts": now - 7200,
                  "importance": "important", "tags": ["t"], "outcome": None}],
    }
    env.ctx.step_counters = {"active": 1, "idle": 1}

    dreamer = Dreamer(SimpleNamespace(is_idle=lambda: True), env.ctx)
    await dreamer._idle_flush_step_logs()

    assert "active" in env.ctx.step_logs  # active session kept
    assert "idle" not in env.ctx.step_logs and "idle" not in env.ctx.step_counters
    processed = await env.dm.db.execute_fetchall(
        "SELECT session_id, processed FROM session_steps ORDER BY session_id")
    assert dict(processed) == {"active": 0, "idle": 1}


# ── F-16: precision_log upsert replaces changed values only ───────────────

async def test_precision_log_replaces_value_and_ignores_same_value_rewrite(env):
    def with_precision(sid, created, importance, value):
        sb = brief(sid, created_at=created, importance=importance)
        sb.precision_items = [{"id": "p1", "type": "link", "value": value, "context_tag": "ctx"}]
        return sb

    await env.dm._flush_batch([with_precision("s1", 1000, "important", "v1")])
    await env.dm._flush_batch([with_precision("s1", 1001, "critical", "v2")])
    row = (await env.dm.db.execute_fetchall(
        "SELECT value, importance, created_at FROM precision_log WHERE precision_id = 'p1'"))[0]
    assert tuple(row) == ("v2", "critical", 1001)

    await env.dm._flush_batch([with_precision("s1", 1002, "background", "v2")])
    row = (await env.dm.db.execute_fetchall(
        "SELECT value, importance, created_at FROM precision_log WHERE precision_id = 'p1'"))[0]
    assert tuple(row) == ("v2", "critical", 1001)  # same value: nothing changes


# ── Hydration: content/anchors load even without session vectors ──────────

async def test_hydration_loads_content_and_anchors_without_session_vectors(env):
    from mnemostroma.conductor import Conductor

    dim = env.config.search.embedding_dim
    await env.dm._flush_batch([brief("s1", embedding=None)])  # no usable session vector
    await env.dm.db.execute(
        "INSERT INTO content_versions (content_id, version, embedding) VALUES ('c1', 1, ?)",
        (np.ones(dim, dtype=np.float16).tobytes(),))
    await env.dm.db.commit()
    await env.dm.save_anchor(Anchor(anchor_id="a1", session_id="s1", brief="b",
                                    anchor_type="event", created_at=1000, updated_at=1000))

    await Conductor()._hydrate_indices(env.ctx)

    assert "s1" in env.ctx.ram_index
    assert env.ctx.content_index.get_current_count() == 1
    assert env.ctx.id_to_cid.get(0) == "c1_1"
    assert env.ctx.anchor_index.get("a1") is not None
