# SPDX-License-Identifier: FSL-1.1-MIT
"""Whole-memory search (F-05): disk-only sessions stay findable after eviction."""
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.feedback.implicit import record_signal
from mnemostroma.memory.dissolver import Dissolver, _eviction_priority
from mnemostroma.memory.hnsw import MatrixSearch, ram_neighbours
from mnemostroma.memory.search import semantic_search
from mnemostroma.memory.session_index import SessionBrief, age_signal
from mnemostroma.observer.continuation_detector import detect_continuation
from mnemostroma.observer.steps.persist_step import _index_chunk_vectors
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.subconscious.anchor import Anchor
from mnemostroma.subconscious.anchor_index import AnchorIndex
from mnemostroma.subconscious.dreamer import AutoBridgeWorker
from mnemostroma.tools.read import ctx_search
from mnemostroma.tuner.conflict import check_conflict

CONFIG = Config.load(Path(__file__).resolve().parents[1] / "config.json")
DAY = 86400


def vec(x=1.0, y=0.0, z=0.0, w=0.0):
    return np.array([x, y, z, w], dtype=np.float32)


def brief(sid, v=None, tags=("t",), importance="important", age_days=0, text=None, **kw):
    sb = SessionBrief(
        session_id=sid, brief=text or f"brief {sid}", tags=list(tags),
        importance=importance, score=0.5, resolution=1.0,
        created_at=int(time.time()) - int(age_days * DAY),
        embedding=np.asarray(v, dtype=np.float32) if v is not None else None,
    )
    for key, value in kw.items():
        setattr(sb, key, value)
    return sb


class StubEmbedder:
    def __init__(self, vector):
        self.vector = np.asarray(vector, dtype=np.float32)

    async def aencode(self, text):
        return self.vector.copy()


class Ctx:
    def __init__(self, persistence=None, query=None):
        self.config = CONFIG
        self.ram_index = {}
        self.sid_to_id = {}
        self.id_to_sid = {}
        self.sid_to_chunk_labels = {}
        self._next_session_label = 0
        self.allocate_chunk_label = SystemContext.allocate_chunk_label.__get__(self)
        self.release_session_labels = SystemContext.release_session_labels.__get__(self)
        self.session_index = MatrixSearch(dim=4)
        self.index_lock = asyncio.Lock()
        self.models = SimpleNamespace(
            embedder=StubEmbedder(query if query is not None else vec()), reranker=None)
        self.persistence = persistence
        self.log_writer = None
        self.metrics = {}
        self.current_intent_vector = None
        self.anchor_index = None
        self.session_repo = None
        self.feedback_tracker = None

    def get_session_label(self, sid):
        if sid not in self.sid_to_id:
            label = self._next_session_label
            self._next_session_label += 1
            self.sid_to_id[sid] = label
            self.id_to_sid[label] = sid
        return self.sid_to_id[sid]

    def indexed(self, sb, v=None, ram=True):
        """Put sb's vector in the index; ram=False leaves a disk-only session."""
        label = self.get_session_label(sb.session_id)
        vector = np.asarray(v if v is not None else sb.embedding, dtype=np.float32)
        self.session_index.add_items([vector], [label])
        if ram:
            self.ram_index[sb.session_id] = sb
        return label


@pytest.fixture
async def store(tmp_path):
    db = await init_db(tmp_path / "t.db")
    storage = SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100)
    dm = DatabaseManager(db, SimpleNamespace(storage=storage))
    dm.ctx = SimpleNamespace(metrics={}, log_writer=None)
    persistence = PersistenceLayer(dm)
    yield dm, persistence
    if dm._worker_task:
        dm._worker_task.cancel()
    await db.close()


async def put(persistence, *briefs):
    for sb in briefs:
        persistence.enqueue_session(sb)
    await persistence.flush()


# --- semantic_search reaches disk-only sessions ------------------------------

async def test_semantic_search_finds_disk_only_session_first(store):
    _, persistence = store
    disk = brief("disk", vec(1, 0, 0, 0), text="disk brief")
    ram = brief("ram", vec(0, 1, 0, 0), text="ram brief")
    await put(persistence, disk)
    ctx = Ctx(persistence, query=vec(1, 0, 0, 0))
    ctx.indexed(disk, ram=False)
    ctx.indexed(ram)

    results = await semantic_search("q", ctx, k=2, top_n=2)

    assert [r.session_id for r in results] == ["disk", "ram"]
    assert results[0].brief == "disk brief"
    assert "disk" not in ctx.ram_index


async def test_semantic_search_skips_ids_gone_from_disk(store):
    _, persistence = store
    disk = brief("disk", vec(0.995, 0.1, 0, 0))
    ram = brief("ram", vec(0, 1, 0, 0))
    await put(persistence, disk)
    ctx = Ctx(persistence, query=vec(1, 0, 0, 0))
    ctx.indexed(brief("ghost", vec(1, 0, 0, 0)), ram=False)
    ctx.indexed(disk, ram=False)
    ctx.indexed(ram)

    results = await semantic_search("q", ctx, k=3, top_n=3)

    assert [r.session_id for r in results] == ["disk", "ram"]


async def test_semantic_search_ram_only_without_persistence():
    disk = brief("disk", vec(1, 0, 0, 0))
    ram = brief("ram", vec(0, 1, 0, 0))
    ctx = Ctx(None, query=vec(1, 0, 0, 0))
    ctx.indexed(disk, ram=False)
    ctx.indexed(ram)

    results = await semantic_search("q", ctx, k=2, top_n=2)

    assert [r.session_id for r in results] == ["ram"]


# --- Dissolver eviction keeps (or drops) labels ------------------------------

async def test_evict_with_persistence_keeps_labels_vectors_and_findability(store):
    _, persistence = store
    old = brief("old", vec(1, 0, 0, 0), importance="background", age_days=10)
    keep = brief("keep", vec(0, 1, 0, 0), importance="principle")
    await put(persistence, old, keep)
    ctx = Ctx(persistence, query=vec(1, 0, 0, 0))
    old_label = ctx.indexed(old)
    keep_label = ctx.indexed(keep)
    chunk_label = ctx.allocate_chunk_label("old")
    ctx.session_index.add_items([vec(0, 0, 1, 0)], [chunk_label])
    count_before = ctx.session_index.get_current_count()

    await Dissolver(ctx).evict_n_oldest(1)

    assert "old" not in ctx.ram_index and "keep" in ctx.ram_index
    assert ctx.sid_to_id["old"] == old_label
    assert ctx.id_to_sid[old_label] == "old"
    assert ctx.id_to_sid[chunk_label] == "old"
    assert ctx.sid_to_chunk_labels["old"] == [chunk_label]
    assert ctx.session_index.get_current_count() == count_before
    labels, _ = ctx.session_index.knn_query(vec(1, 0, 0, 0), k=1)
    assert labels == [old_label]
    assert ctx.id_to_sid[keep_label] == "keep"

    results = await semantic_search("q", ctx, k=5, top_n=5)
    assert results[0].session_id == "old"
    assert "old" not in ctx.ram_index


async def test_evict_without_persistence_drops_labels_and_vectors():
    old = brief("old", vec(1, 0, 0, 0), importance="background", age_days=10)
    keep = brief("keep", vec(0, 1, 0, 0), importance="principle")
    ctx = Ctx(None)
    ctx.indexed(old)
    ctx.indexed(keep)
    chunk_label = ctx.allocate_chunk_label("old")
    ctx.session_index.add_items([vec(0, 0, 1, 0)], [chunk_label])

    await Dissolver(ctx).evict_n_oldest(1)

    assert "old" not in ctx.ram_index
    assert "old" not in ctx.sid_to_id
    assert "old" not in ctx.id_to_sid.values()
    assert "old" not in ctx.sid_to_chunk_labels
    assert ctx.session_index.get_current_count() == 1
    labels, _ = ctx.session_index.knn_query(vec(1, 0, 0, 0), k=5)
    assert [ctx.id_to_sid.get(lab) for lab in labels] == ["keep"]


# --- ctx_search merges RAM and disk ------------------------------------------

async def test_ctx_search_ram_first_then_disk_newest_no_duplicates(store):
    _, persistence = store
    r1 = brief("r1", tags=("python", "backend"), score=0.9)
    r2 = brief("r2", tags=("python", "backend"), score=0.7)
    d_new = brief("d_new", tags=("python", "backend"), age_days=1)
    d_old = brief("d_old", tags=("python", "backend"), age_days=10)
    partial = brief("partial", tags=("python",), age_days=0)
    await put(persistence, r1, r2, d_new, d_old, partial)
    ctx = Ctx(persistence)
    ctx.ram_index = {"r1": r1, "r2": r2}

    results = await ctx_search(["python", "backend"], ctx, limit=10)

    assert [r.session_id for r in results] == ["r1", "r2", "d_new", "d_old"]


async def test_ctx_search_limit_cuts_disk_tail(store):
    _, persistence = store
    r1 = brief("r1", tags=("python",), score=0.9)
    d_new = brief("d_new", tags=("python",), age_days=1)
    d_old = brief("d_old", tags=("python",), age_days=10)
    await put(persistence, r1, d_new, d_old)
    ctx = Ctx(persistence)
    ctx.ram_index = {"r1": r1}

    results = await ctx_search(["python"], ctx, limit=2)

    assert [r.session_id for r in results] == ["r1", "d_new"]


async def test_ctx_search_importance_filters_ram_and_disk(store):
    _, persistence = store
    ram_crit = brief("ram_crit", tags=("python",), importance="critical", score=0.9)
    ram_imp = brief("ram_imp", tags=("python",), importance="important", score=0.8)
    disk_crit = brief("disk_crit", tags=("python",), importance="critical", age_days=1)
    disk_imp = brief("disk_imp", tags=("python",), importance="important", age_days=1)
    await put(persistence, ram_crit, ram_imp, disk_crit, disk_imp)
    ctx = Ctx(persistence)
    ctx.ram_index = {"ram_crit": ram_crit, "ram_imp": ram_imp}

    results = await ctx_search(["python"], ctx, importance="critical", limit=10)

    assert [r.session_id for r in results] == ["ram_crit", "disk_crit"]


@pytest.mark.parametrize("days,signal", [(1, "fresh"), (8, "actual"), (31, "stale"), (91, "archive")])
async def test_ctx_search_age_filter_applies_to_ram_and_disk(store, days, signal):
    _, persistence = store
    ram_sb = brief("ram_sb", tags=("python",), age_days=days)
    disk_sb = brief("disk_sb", tags=("python",), age_days=days)
    await put(persistence, disk_sb)
    ctx = Ctx(persistence)
    ctx.ram_index = {"ram_sb": ram_sb}

    results = await ctx_search(["python"], ctx, age=signal, limit=10)

    assert {r.session_id for r in results} == {"ram_sb", "disk_sb"}


@pytest.mark.parametrize("age_days,expected", [
    (6, "fresh"), (7, "fresh"), (8, "actual"),
    (29, "actual"), (30, "actual"), (31, "stale"),
    (89, "stale"), (90, "stale"), (91, "archive"),
])
def test_age_signal_thresholds(age_days, expected):
    now = 100 * DAY
    assert age_signal(now - age_days * DAY, now) == expected


# --- record_signal reaches disk ----------------------------------------------

async def test_record_signal_updates_disk_only_session(store):
    dm, persistence = store
    sb = brief("disk", implicit_score=0.5, use_count=0, deep_use_count=0)
    await put(persistence, sb)
    ctx = Ctx(persistence)

    await record_signal("disk", "DEEP_USE", ctx)
    await persistence.flush()
    await record_signal("disk", "USE", ctx)
    await persistence.flush()
    await record_signal("disk", "IGNORE", ctx)
    await persistence.flush()

    loaded = await dm.get_session_by_id("disk")
    alpha = CONFIG.feedback.ema_alpha
    weight = CONFIG.feedback.weights["DEEP_USE"]
    expected = 0.5 * (1 - alpha) + (0.5 + weight) * alpha
    use_weight = CONFIG.feedback.weights["USE"]
    expected = expected * (1 - alpha) + (0.5 + use_weight) * alpha
    ignore_weight = CONFIG.feedback.weights["IGNORE"]
    expected = expected * (1 - alpha) + (0.5 + ignore_weight) * alpha
    assert loaded.use_count == 2
    assert loaded.deep_use_count == 1
    assert loaded.last_use_ts is not None
    assert loaded.implicit_score == pytest.approx(expected)
    assert "disk" not in ctx.ram_index


# --- MatrixSearch label replacement / removal --------------------------------

def test_add_items_replaces_existing_label():
    ms = MatrixSearch(dim=4)
    ms.add_items([vec(1, 0, 0, 0)], [7])
    ms.add_items([vec(0, 1, 0, 0)], [7])

    assert ms.get_current_count() == 1
    labels, dists = ms.knn_query(vec(0, 1, 0, 0), k=1)
    assert labels == [7] and dists[0] == pytest.approx(0.0, abs=1e-6)
    labels, dists = ms.knn_query(vec(1, 0, 0, 0), k=1)
    assert labels == [7] and dists[0] == pytest.approx(1.0)


def test_add_items_mixed_new_known_and_duplicate_new_label():
    ms = MatrixSearch(dim=4)
    ms.add_items([vec(1, 0, 0, 0), vec(0, 1, 0, 0)], [1, 2])
    ms.add_items(
        [vec(0, 0, 1, 0), vec(0, 0, 0, 1), vec(1, 1, 0, 0), vec(0, 1, 1, 0)],
        [1, 2, 3, 3],
    )

    assert ms.get_current_count() == 3
    assert sorted(ms._labels) == [1, 2, 3]
    expected = {1: vec(0, 0, 1, 0), 2: vec(0, 0, 0, 1), 3: vec(0, 1, 1, 0)}
    for label, query in expected.items():
        labels, dists = ms.knn_query(query, k=1)
        assert labels == [label] and dists[0] == pytest.approx(0.0, abs=1e-6)


def test_remove_items_keeps_label_vector_alignment():
    ms = MatrixSearch(dim=4)
    ms.add_items([vec(1, 0, 0, 0), vec(0, 1, 0, 0), vec(0, 0, 1, 0)], [1, 2, 3])
    ms.remove_items([2, 99])

    assert ms.get_current_count() == 2
    assert sorted(ms._labels) == [1, 3]
    for label, query in ((1, vec(1, 0, 0, 0)), (3, vec(0, 0, 1, 0))):
        labels, dists = ms.knn_query(query, k=1)
        assert labels == [label] and dists[0] == pytest.approx(0.0, abs=1e-6)


# --- chunk vectors of a previous message are removed -------------------------

def test_second_message_replaces_chunks_and_empty_message_clears_them():
    ctx = Ctx(None)
    summary = brief("s1", vec(1, 0, 0, 0))
    ctx.indexed(summary)
    _index_chunk_vectors(ctx, "s1", [vec(0, 1, 0, 0), vec(0, 0, 1, 0)])
    first = list(ctx.sid_to_chunk_labels["s1"])

    _index_chunk_vectors(ctx, "s1", [vec(0, 0, 0, 1)])
    second = ctx.sid_to_chunk_labels["s1"]
    assert len(second) == 1 and not set(second) & set(first)
    assert all(ctx.id_to_sid.get(lab) is None for lab in first)
    assert ctx.id_to_sid[second[0]] == "s1"
    assert ctx.session_index.get_current_count() == 2
    labels, _ = ctx.session_index.knn_query(vec(0, 1, 0, 0), k=2)
    assert not set(labels) & set(first)

    _index_chunk_vectors(ctx, "s1", [])
    assert "s1" not in ctx.sid_to_chunk_labels
    assert ctx.id_to_sid.get(second[0]) is None
    assert ctx.session_index.get_current_count() == 1
    labels, _ = ctx.session_index.knn_query(vec(0, 0, 0, 1), k=1)
    assert labels == [ctx.sid_to_id["s1"]]


# --- ram_neighbours feeds conflict / continuation ----------------------------

def _disk_closer_than_ram(ctx, ram_vecs, n_disk=12):
    for i in range(n_disk):
        sb = brief(f"disk{i}", vec(1, 0, 0, 0), importance="critical")
        ctx.indexed(sb, ram=False)
    for i, rv in enumerate(ram_vecs):
        sb = brief(f"ram{i}", rv, importance="critical")
        ctx.indexed(sb)


def test_ram_neighbours_skips_closer_disk_sessions():
    ctx = Ctx(None)
    _disk_closer_than_ram(ctx, [vec(0.9, 0.4358899, 0, 0), vec(0.8, 0.6, 0, 0)])
    ram_labels = {ctx.sid_to_id["ram0"], ctx.sid_to_id["ram1"]}

    labels, dists = ram_neighbours(ctx, vec(1, 0, 0, 0), 2)

    assert set(labels) == ram_labels
    assert labels[0] == ctx.sid_to_id["ram0"]
    assert dists == pytest.approx([0.1, 0.2], abs=1e-5)


def test_conflict_check_still_sees_ram_neighbour_behind_disk_ones():
    ctx = Ctx(None)
    _disk_closer_than_ram(ctx, [vec(1, 0, 0, 0)])
    ram_sb = ctx.ram_index["ram0"]
    ram_sb.created_at = int(time.time()) - DAY
    ram_sb.content_full = "postgresql chosen as primary storage database"
    ram_sb.tags = ["decision:postgresql for the storage"]
    new_sb = brief(
        "new", vec(1, 0, 0, 0), importance="critical",
        text="mongodb selected instead for persistence",
        content_full="mongodb selected instead for persistence",
        tags=("decision:mongodb for the storage",),
    )
    ctx.models = SimpleNamespace(embedder=SimpleNamespace(encode=lambda text: np.ones(4)))

    assert check_conflict(new_sb, ctx) is True
    assert new_sb.conflict_flag and ram_sb.conflict_flag


def test_continuation_check_still_sees_ram_neighbour_behind_disk_ones():
    ctx = Ctx(None)
    _disk_closer_than_ram(ctx, [vec(0.9, 0.4358899, 0, 0)])
    ram_sb = ctx.ram_index["ram0"]
    ram_sb.tags = ["python", "memory"]

    result = detect_continuation(
        vec(1, 0, 0, 0), ["python", "memory"], ctx, max_lookback=1)

    assert result["state"] == "continuation"
    assert result["continuation_of"] == "ram0"


# --- F-24 eviction priority ----------------------------------------------------

def test_eviction_priority_newer_beats_older():
    new = brief("new", importance="important", age_days=1)
    old = brief("old", importance="important", age_days=10)
    assert _eviction_priority(new) > _eviction_priority(old)


def test_eviction_priority_past_90_days_important_outranks_background():
    background = brief("bg", importance="background", age_days=100)
    important = brief("imp", importance="important", age_days=100)
    assert _eviction_priority(important) > _eviction_priority(background)
    assert _eviction_priority(important)[0] == _eviction_priority(background)[0] == 0.0
    ordered = sorted([important, background], key=_eviction_priority)
    assert ordered[0].session_id == "bg"


# --- F-11 AutoBridge anchor collection -----------------------------------------

def _anchor(aid, sid, brief_text, facts):
    now = int(time.time())
    return Anchor(
        anchor_id=aid, session_id=sid, brief=brief_text, anchor_type="decision",
        key_facts=[{"type": "technology", "value": f} for f in facts],
        flags={}, decay_level=0, access_count=0,
        last_accessed_at=now, created_at=now, updated_at=now)


def test_autobridge_collects_real_anchors_for_this_session_only_capped():
    index = AnchorIndex(max_capacity=100)
    index.put(_anchor("a1", "s1", "chose postgresql", ["PostgreSQL", "sqlite"]))
    index.put(_anchor("a2", "s1", "migrated auth", ["JWT"]))
    index.put(_anchor("a3", "other", "other secret brief", ["OtherFact"]))
    ctx = Ctx(None)
    ctx.anchor_index = index
    worker = AutoBridgeWorker(object(), ctx)

    texts = worker._collect_session_anchors("s1")

    assert len(texts) == 2
    joined = "\n".join(texts)
    assert "chose postgresql" in joined and "PostgreSQL" in joined and "sqlite" in joined
    assert "migrated auth" in joined and "JWT" in joined
    assert "other secret brief" not in joined and "OtherFact" not in joined

    for i in range(30):
        index.put(_anchor(f"b{i}", "s1", f"extra {i}", [f"fact{i}"]))
    assert len(worker._collect_session_anchors("s1")) == 20
