# SPDX-License-Identifier: FSL-1.1-MIT
"""Ranking: relevance = mean of the reranker and the vector closeness, both rescaled per query.

Real SQLite for stored texts; stub embedder/reranker and a real cosine index.
"""
import asyncio
import math
import time
import warnings
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from mnemostroma.config import Config, ScoreConfig
from mnemostroma.core import SystemContext
from mnemostroma.memory import search as search_mod
from mnemostroma.memory.hnsw import MatrixSearch
from mnemostroma.memory.search import _candidate_texts, _closeness, _stretched, semantic_search
from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db

CONFIG = Config.load(Path(__file__).resolve().parents[1] / "config.json")
DAY = 86400


def vec_cos(c):
    """Unit 4-vector whose cosine with (1,0,0,0) is c (distance 1-c)."""
    return np.array([c, math.sqrt(max(0.0, 1.0 - c * c)), 0.0, 0.0], dtype=np.float32)


def brief(sid, c=1.0, *, age_days=0, importance="important", tags=("t",),
          text=None, content_full=None):
    return SessionBrief(
        session_id=sid, brief=text or f"brief {sid}", tags=list(tags),
        importance=importance, score=0.5, resolution=1.0,
        created_at=int(time.time()) - int(age_days * DAY),
        embedding=vec_cos(c), content_full=content_full,
    )


class StubEmbedder:
    async def aencode(self, text):
        return vec_cos(1.0)


class StubReranker:
    """score() aligned to candidate order; records the texts it received."""

    def __init__(self, scores=0.0):
        self.scores = scores  # float constant, list, or callable(text, i)
        self.calls = []

    def score(self, query, texts):
        self.calls.append((query, list(texts)))
        if callable(self.scores):
            return [float(self.scores(t, i)) for i, t in enumerate(texts)]
        if isinstance(self.scores, (list, tuple)):
            return [float(s) for s in self.scores]
        return [float(self.scores)] * len(texts)


class Ctx:
    def __init__(self, persistence=None, reranker=None):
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
        self.models = SimpleNamespace(embedder=StubEmbedder(), reranker=reranker)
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

    def indexed(self, sb, ram=True):
        label = self.get_session_label(sb.session_id)
        self.session_index.add_items([sb.embedding], [label])
        if ram:
            self.ram_index[sb.session_id] = sb
        return sb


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


@pytest.fixture
def identity(monkeypatch):
    """Ordering reflects relevance only (score == relevance passed in)."""
    async def fake(relevance, *args, **kwargs):
        return relevance
    monkeypatch.setattr(search_mod, "calculate_score", fake)


# --- _closeness ---------------------------------------------------------------

def test_closeness_nearest_one_farthest_zero_monotonic():
    out = _closeness([0.3, 0.1, 0.2, 0.9])
    assert out == pytest.approx([0.75, 1.0, 0.875, 0.0])
    by_distance = sorted(zip([0.3, 0.1, 0.2, 0.9], out))
    values = [v for _, v in by_distance]
    assert values == sorted(values, reverse=True)


def test_closeness_single_candidate_is_one():
    assert _closeness([0.42]) == pytest.approx([1.0])


def test_closeness_equal_distances_all_one_no_nan():
    out = _closeness([0.5, 0.5, 0.5])
    assert out == pytest.approx([1.0, 1.0, 1.0])
    assert np.all(np.isfinite(out))


def test_closeness_tiny_spread_is_ones_no_nan():
    out = _closeness([1.0, 1.0 + 5e-10])
    assert out == pytest.approx([1.0, 1.0])
    assert np.all(np.isfinite(out))


# --- semantic_search relevance = mean(sigmoid, closeness) ---------------------

async def test_equal_reranker_scores_leave_the_order_to_closeness(identity):
    ctx = Ctx(None, reranker=StubReranker(0.0))
    for sid, c in (("a", 1.0), ("b", 0.8), ("c", 0.6)):  # distances 0, .2, .4
        ctx.indexed(brief(sid, c))
    results = await semantic_search("q", ctx, k=3, top_n=3)
    assert [r.session_id for r in results] == ["a", "b", "c"]
    assert [r.score for r in results] == pytest.approx([0.5, 0.25, 0.0])  # closeness 1, .5, 0 halved


async def test_constant_reranker_nearest_old_beats_fresh(store):
    """Real scoring: closeness rescaling lets a nearer older session win."""
    _, persistence = store
    old = brief("old", 0.90, age_days=10)
    fresh1 = brief("fresh1", 0.87)
    fresh2 = brief("fresh2", 0.86)
    await put(persistence, old, fresh1, fresh2)
    ctx = Ctx(persistence, reranker=StubReranker(0.0))
    for sb in (old, fresh1, fresh2):
        ctx.indexed(sb)
    results = await semantic_search("q", ctx, k=3, top_n=3)
    assert results[0].session_id == "old"
    assert results[0].score > results[1].score


async def test_informative_reranker_reorders_close_neighbours(identity):
    ctx = Ctx(None, reranker=StubReranker([-2.0, 2.0, -2.0]))
    for sid, c in (("a", 1.0), ("b", 0.99), ("c", 0.0)):  # b closeness .99
        ctx.indexed(brief(sid, c))
    results = await semantic_search("q", ctx, k=3, top_n=3)
    assert [r.session_id for r in results] == ["b", "a", "c"]
    assert [r.score for r in results] == pytest.approx([(0.99 + 1) / 2, 0.5, 0.0])


async def test_without_reranker_closeness_alone_decides(identity):
    ctx = Ctx(None, reranker=None)
    for sid, c in (("a", 0.7), ("b", 0.68), ("c", 0.1)):  # distances .3,.32,.9
        ctx.indexed(brief(sid, c))
    results = await semantic_search("q", ctx, k=3, top_n=3)
    assert [r.session_id for r in results] == ["a", "b", "c"]
    assert [r.score for r in results] == pytest.approx([1.0, 0.58 / 0.6, 0.0])


async def test_missing_hit_does_not_shift_relevance_or_texts(store, identity):
    _, persistence = store
    mid = brief("mid", 0.9, content_full="mid disk text")
    ram = brief("ram", 0.8, content_full="ram text")
    far = brief("far", 0.5, content_full="far text")
    await put(persistence, mid, far)
    reranker = StubReranker(0.0)
    ctx = Ctx(persistence, reranker=reranker)
    ctx.indexed(brief("ghost", 1.0), ram=False)  # nearest, gone from disk
    ctx.indexed(mid, ram=False)
    ctx.indexed(ram)
    ctx.indexed(far, ram=False)
    results = await semantic_search("q", ctx, k=4, top_n=4)
    assert [r.session_id for r in results] == ["mid", "ram", "far"]
    # closeness over remaining distances [.1,.2,.5], halved: equal reranker scores add nothing
    assert [r.score for r in results] == pytest.approx([0.5, 0.375, 0.0])
    assert reranker.calls[0][1] == ["mid disk text", "ram text", "far text"]


async def test_extreme_logits_no_nan_no_exception(identity):
    ctx = Ctx(None, reranker=StubReranker([1000.0, -1000.0, 1000.0]))
    for sid, c in (("a", 1.0), ("b", 0.8), ("c", 0.6)):
        ctx.indexed(brief(sid, c))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        results = await semantic_search("q", ctx, k=3, top_n=3)
    assert all(math.isfinite(r.score) for r in results)
    assert [r.session_id for r in results] == ["a", "c", "b"]
    assert [r.score for r in results] == pytest.approx([1.0, 0.5, 0.25])


# --- candidate texts: disk first, then brief.content_full, then brief+tags ---

async def test_reranker_gets_disk_starts_in_candidate_order(store, identity):
    _, persistence = store
    evicted = brief("evicted", 1.0, content_full="E" * 1500)
    in_ram = brief("in_ram", 0.99, content_full="D" * 1500)
    await put(persistence, evicted, in_ram)
    in_ram.content_full = "stale ram text"  # disk must win over the RAM copy
    unflushed = brief("unflushed", 0.98, content_full="U" * 1500)
    reranker = StubReranker(0.0)
    ctx = Ctx(persistence, reranker=reranker)
    ctx.indexed(evicted, ram=False)
    ctx.indexed(in_ram)
    ctx.indexed(unflushed)
    await semantic_search("q", ctx, k=3, top_n=3)
    texts = reranker.calls[0][1]
    assert texts == ["E" * 1000, "D" * 1000, "U" * 1000]
    assert all(len(t) == 1000 for t in texts)


async def test_get_session_texts_truncates_and_skips_empty_and_null(store):
    _, persistence = store
    await put(persistence,
              brief("full", 1.0, content_full="x" * 1500),
              brief("empty", 1.0, content_full=""),
              brief("null", 1.0, content_full=None))
    got = await persistence.get_session_texts(
        ["full", "empty", "null", "absent"], 1000)
    assert got == {"full": "x" * 1000}


async def test_candidate_texts_fall_back_to_unflushed_content_full(store):
    _, persistence = store
    sb = brief("ram", 1.0, content_full="not flushed " + "y" * 2000)
    ctx = SimpleNamespace(persistence=persistence)
    assert await _candidate_texts([sb], ctx) == [("not flushed " + "y" * 2000)[:1000]]


@pytest.mark.parametrize("content_full", ["", None])
async def test_candidate_texts_fall_back_to_brief_and_tags(store, content_full):
    _, persistence = store
    await put(persistence, brief("disk", 1.0, text="disk brief", tags=("alpha", "beta"),
                                 content_full=content_full))
    ram_only = brief("ram", 1.0, text="ram brief", tags=("gamma",),
                     content_full=content_full)
    ctx = SimpleNamespace(persistence=persistence)
    assert await _candidate_texts([ram_only], ctx) == ["ram brief gamma"]
    evicted = brief("disk", 1.0, text="disk brief", tags=("alpha", "beta"),
                    content_full=content_full)
    assert await _candidate_texts([evicted], ctx) == ["disk brief alpha beta"]


async def test_candidate_texts_without_persistence():
    sb = brief("ram", 1.0, content_full="z" * 1200)
    bare = brief("bare", 1.0, text="only brief", tags=("t1", "t2"))
    ctx = SimpleNamespace(persistence=None)
    assert await _candidate_texts([sb, bare], ctx) == ["z" * 1000, "only brief t1 t2"]


async def test_search_without_persistence_reranker_reads_ram_text(identity):
    reranker = StubReranker(0.0)
    ctx = Ctx(None, reranker=reranker)
    ctx.indexed(brief("ram", 1.0, content_full="ram only text"))
    results = await semantic_search("q", ctx, k=1, top_n=1)
    assert [r.session_id for r in results] == ["ram"]
    assert reranker.calls[0][1] == ["ram only text"]


async def test_ids_with_quotes_are_safe(store, identity):
    _, persistence = store
    quoted = "o'brien \"quoted\""
    injected = "x' OR '1'='1"
    await put(persistence,
              brief(quoted, 1.0, content_full="quoted disk text"),
              brief(injected, 0.99, content_full="injected disk text"),
              brief("plain", 0.98, content_full="plain disk text"))
    got = await persistence.get_session_texts([quoted, injected, "no'pe"], 1000)
    assert got == {quoted: "quoted disk text", injected: "injected disk text"}

    reranker = StubReranker(0.0)
    ctx = Ctx(persistence, reranker=reranker)
    for sid, c in ((quoted, 1.0), (injected, 0.99), ("plain", 0.98)):
        ctx.indexed(brief(sid, c), ram=False)
    results = await semantic_search("q", ctx, k=3, top_n=3)
    assert [r.session_id for r in results] == [quoted, injected, "plain"]
    assert reranker.calls[0][1] == [
        "quoted disk text", "injected disk text", "plain disk text"]


# --- the final order, with the real calculate_score ---------------------------

async def _order(reranker, *briefs, config=CONFIG):
    ctx = Ctx(None, reranker=reranker)
    ctx.config = config
    for sb in briefs:
        ctx.indexed(sb)
    return [r.session_id for r in await semantic_search("q", ctx, k=20, top_n=20)]


async def test_what_was_asked_for_beats_what_is_fresh():
    fresh = [brief(f"fresh{i}", 0.88 - i / 1000) for i in range(6)]
    # saturated, as in real life: a sigmoid makes 1.00 of 6 and 0.97 of 3.5
    order = await _order(StubReranker([6.0] + [3.5] * 6), brief("asked", 0.90, age_days=200), *fresh)
    assert order[0] == "asked"


async def test_passed_deadline_does_not_hide_the_right_note():
    asked = brief("asked", 0.90)
    asked.urgency_expired = True
    others = [brief(f"other{i}", 0.88 - i / 100) for i in range(6)]
    assert (await _order(StubReranker([4.0] + [2.0] * 6), asked, *others))[0] == "asked"


async def test_of_equal_notes_the_newest_comes_first_and_the_expired_last():
    late = brief("late", 0.9)
    late.urgency_expired = True
    order = await _order(StubReranker(1.0), brief("old", 0.9, age_days=60), late, brief("new", 0.9), brief("far", 0.1))
    assert order[0] == "new"
    assert order[-1] == "far"
    assert order.index("late") > order.index("new")


async def test_search_weights_come_from_the_config():
    import dataclasses
    briefs = brief("near", 0.9, age_days=200), brief("fresh", 0.8)
    assert (await _order(None, *briefs))[0] == "near"
    freshness_only = dataclasses.replace(CONFIG.score, weight_relevance_search=0.0, weight_temporal_search=1.0,
                                         weight_importance_search=0.0)
    config = SimpleNamespace(manifest=None, importance=CONFIG.importance, score=freshness_only)
    assert (await _order(None, *briefs, config=config))[0] == "fresh"


def test_stretched_orders_and_does_not_blow_up_noise():
    assert _stretched([-2.0, 0.0, 2.0]) == pytest.approx([0.0, 0.5, 1.0])
    assert _stretched([5.00, 5.05]) == pytest.approx([0.0, 0.05])
    assert _stretched([3.0]) == pytest.approx([0.0])
    assert len(_stretched([])) == 0


@pytest.mark.parametrize("stored, expected", [
    ((0.6, 0.3, 0.1), (0.80, 0.13, 0.07)),  # in every config up to 2.6.14, never read
    ((None, None, None), (0.80, 0.13, 0.07)),
    ((0.7, 0.2, 0.1), (0.7, 0.2, 0.1)),  # chosen by the user
])
def test_untouched_old_weights_give_way_to_the_new_ones(stored, expected):
    data = {"weight_relevance": 0.5, "weight_temporal": 0.3, "weight_importance": 0.2, "temporal_decay_lambda": 0.05,
            "unknown": 1}
    names = ("weight_relevance_search", "weight_temporal_search", "weight_importance_search")
    data.update({n: v for n, v in zip(names, stored) if v is not None})
    score = ScoreConfig.from_dict(data)
    assert tuple(getattr(score, n) for n in names) == expected
    assert score.expired_factor_search == 0.9
    assert (score.weight_relevance, score.weight_temporal, score.weight_importance) == (0.5, 0.3, 0.2)


async def test_write_profile_is_unchanged():
    from mnemostroma.memory.scoring import calculate_score
    ctx, now = SimpleNamespace(config=CONFIG), int(time.time())
    plain = await calculate_score(1.0, now, "important", ctx, implicit_score=1.0)
    assert plain == pytest.approx(0.5 + 0.3 + 0.2 * CONFIG.importance.weight_important, abs=1e-3)
    late = await calculate_score(1.0, now, "important", ctx, implicit_score=1.0, urgency_expired=True)
    assert late == pytest.approx(plain / 2, abs=1e-3)
