# SPDX-License-Identifier: FSL-1.1-MIT
"""Word search (session_words FTS5) following sessions, and hybrid ranking.

Real SQLite through init_db / DatabaseManager / PersistenceLayer; stub
embedder/reranker and a real cosine index, in the style of
tests/test_search_ranking.py and tests/test_storage_durability.py.
"""
import asyncio
import contextlib
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import numpy as np
import pytest

from mnemostroma import watchdog
from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.memory import search as search_mod
from mnemostroma.memory.hnsw import MatrixSearch
from mnemostroma.memory.search import _closeness, _distance, semantic_search
from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.storage import sqlite as sqlite_mod
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db

CONFIG = Config.load(Path(__file__).resolve().parents[1] / "config.json")
DAY = 86400


def vec_cos(c):
    return np.array([c, math.sqrt(max(0.0, 1.0 - c * c)), 0.0, 0.0], dtype=np.float32)


def brief(sid, c=1.0, *, text=None, content_full=None, age_days=0, embedding=True):
    return SessionBrief(
        session_id=sid, brief=text or f"brief {sid}", tags=["t"],
        importance="important", score=0.5, resolution=1.0,
        created_at=int(time.time()) - int(age_days * DAY),
        embedding=vec_cos(c) if embedding else None, content_full=content_full,
    )


async def make_store(db_path):
    db = await init_db(db_path)
    storage = SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100)
    dm = DatabaseManager(db, SimpleNamespace(storage=storage))
    dm.ctx = SimpleNamespace(metrics={}, log_writer=None)
    dm.path = Path(db_path)
    dm._persistence = PersistenceLayer(dm)
    return dm


async def close_store(dm):
    if dm._worker_task:
        dm._worker_task.cancel()
    await dm.db.close()


@pytest.fixture
async def store(tmp_path):
    dm = await make_store(tmp_path / "t.db")
    yield dm, dm._persistence
    await close_store(dm)


async def put(persistence, *briefs):
    for sb in briefs:
        persistence.enqueue_session(sb)
    await persistence.flush()


async def word_ids(persistence, word):
    rows = await persistence.search_session_words(f'"{word}"*', 20)
    return [r[0] for r in rows]


async def index_rowids(dm, sid):
    return await dm.db.execute_fetchall(
        "SELECT rowid, body FROM session_words WHERE session_id = ?", (sid,))


# --- 1. session_words follows sessions ---------------------------------------

async def test_insert_indexes_brief_and_content(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha summary", content_full="bravo body"))
    assert await word_ids(persistence, "alpha") == ["s1"]
    assert await word_ids(persistence, "bravo") == ["s1"]
    assert len(await index_rowids(dm, "s1")) == 1


async def test_upsert_with_new_text_replaces_old(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha one", content_full="bravo old"))
    await put(persistence, brief("s1", text="gamma two", content_full="delta new"))
    assert await word_ids(persistence, "alpha") == []
    assert await word_ids(persistence, "bravo") == []
    assert await word_ids(persistence, "gamma") == ["s1"]
    assert await word_ids(persistence, "delta") == ["s1"]
    assert len(await index_rowids(dm, "s1")) == 1


async def test_upsert_with_none_content_keeps_old_text(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha one", content_full="bravo kept"))
    await put(persistence, brief("s1", text="gamma two", content_full=None))
    assert await word_ids(persistence, "gamma") == ["s1"]
    assert await word_ids(persistence, "bravo") == ["s1"]  # COALESCE keeps content_full
    rows = await dm.db.execute_fetchall(
        "SELECT content_full FROM sessions WHERE session_id = 's1'")
    assert rows[0][0] == "bravo kept"  # brief loader excludes it; check the column


async def test_null_content_full_drops_content_keeps_brief(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha summary", content_full="bravo body"))
    await persistence.null_content_full("s1")
    assert await word_ids(persistence, "bravo") == []
    assert await word_ids(persistence, "alpha") == ["s1"]
    rows = await dm.db.execute_fetchall(
        "SELECT content_full FROM sessions WHERE session_id = 's1'")
    assert rows[0][0] is None


async def test_delete_session_removes_words(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha summary"))
    await dm.delete_session("s1")
    assert await word_ids(persistence, "alpha") == []
    assert await index_rowids(dm, "s1") == []


async def test_edited_or_masked_text_replaces_indexed_text(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha secretword", content_full="bravo hideme"))
    await dm.db.execute(
        "UPDATE sessions SET brief = 'alpha masked', content_full = 'bravo ***' "
        "WHERE session_id = 's1'")
    await dm.db.commit()
    assert await word_ids(persistence, "secretword") == []
    assert await word_ids(persistence, "hideme") == []
    assert await word_ids(persistence, "alpha") == ["s1"]
    assert await word_ids(persistence, "bravo") == ["s1"]
    assert len(await index_rowids(dm, "s1")) == 1


async def test_many_upserts_leave_no_duplicates_and_only_last_text(store):
    dm, persistence = store
    for i in range(10):
        await put(persistence, brief("s1", text=f"word{i}nflection v{i}",
                                     content_full=f"body{i} text"))
    rows = await index_rowids(dm, "s1")
    assert len(rows) == 1
    assert "word9nflection" in rows[0][1] and "body9" in rows[0][1]
    for i in range(9):
        assert await word_ids(persistence, f"word{i}nflection") == []
        assert await word_ids(persistence, f"body{i}") == []


async def test_unchanged_upsert_does_not_touch_index_row(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha summary", content_full="bravo body"),
              brief("s2", text="gamma other"))  # s2 keeps max(rowid) above s1's
    before = await index_rowids(dm, "s1")
    again = brief("s1", text="alpha summary", content_full="bravo body")
    again.importance = "critical"  # a real change, just not to the indexed text
    await put(persistence, again)
    await dm.db.execute("UPDATE sessions SET importance = 'important' WHERE session_id = 's1'")
    await dm.db.commit()
    assert await index_rowids(dm, "s1") == before  # same rowid, same body


async def test_vacuum_breaks_nothing(store):
    dm, persistence = store
    await put(persistence, brief("s1", text="alpha summary", content_full="bravo body"))
    await dm.db.commit()
    await dm.db.execute("VACUUM")
    assert await word_ids(persistence, "alpha") == ["s1"]
    assert await word_ids(persistence, "bravo") == ["s1"]
    await put(persistence, brief("s2", text="gamma later"))
    assert await word_ids(persistence, "gamma") == ["s2"]
    assert len(await index_rowids(dm, "s1")) == 1


async def test_existing_db_without_index_is_backfilled_by_init(tmp_path):
    path = tmp_path / "old.db"
    dm = await make_store(path)
    await put(dm._persistence,
              brief("s1", text="alpha one", content_full="bravo kept"),
              brief("s2", text="gamma two"))
    await close_store(dm)
    async with aiosqlite.connect(path) as raw:
        for trig in ("session_words_ai", "session_words_ad", "session_words_au"):
            await raw.execute(f"DROP TRIGGER IF EXISTS {trig}")
        await raw.execute("DROP TABLE IF EXISTS session_words")
        await raw.commit()
    dm = await make_store(path)
    try:
        assert await word_ids(dm._persistence, "alpha") == ["s1"]
        assert await word_ids(dm._persistence, "bravo") == ["s1"]
        assert await word_ids(dm._persistence, "gamma") == ["s2"]
        assert len(await index_rowids(dm, "s1")) == 1
    finally:
        await close_store(dm)


async def test_reopening_twice_is_idempotent_and_orphans_vanish(tmp_path):
    path = tmp_path / "t.db"
    dm = await make_store(path)
    await put(dm._persistence, brief("s1", text="alpha one"), brief("s2", text="gamma two"))
    await dm.db.execute(
        "INSERT INTO session_words(session_id, body) VALUES ('ghost', 'orphanword')")
    await dm.db.commit()
    await close_store(dm)
    for _ in range(2):
        dm = await make_store(path)
        try:
            assert await word_ids(dm._persistence, "orphanword") == []
            assert await word_ids(dm._persistence, "alpha") == ["s1"]
            assert await word_ids(dm._persistence, "gamma") == ["s2"]
            assert len(await index_rowids(dm, "s1")) == 1
            assert len(await index_rowids(dm, "s2")) == 1
            assert await index_rowids(dm, "ghost") == []
        finally:
            await close_store(dm)


# --- 2. SQLite without FTS5 ---------------------------------------------------

async def test_without_fts5_init_writes_and_search_degrade(tmp_path, monkeypatch, caplog):
    path = tmp_path / "nofts.db"
    dm = await make_store(path)  # a build with FTS5: triggers exist
    await put(dm._persistence, brief("old", text="legacy words"))
    await close_store(dm)
    monkeypatch.setattr(sqlite_mod, "SESSION_WORDS",
                        ["CREATE VIRTUAL TABLE x USING nosuchmodule(y)"])
    dm = await make_store(path)  # init_db must not raise, and must drop the triggers
    try:
        triggers = await dm.db.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name IN ('session_words_ai','session_words_ad','session_words_au')")
        assert triggers == []
        await put(dm._persistence, brief("s1", text="alpha one"))
        await put(dm._persistence, brief("s1", text="gamma two"))
        assert (await dm.get_session_by_id("s1")).brief == "gamma two"
        await dm.delete_session("s1")
        assert await dm.get_session_by_id("s1") is None
        with caplog.at_level("WARNING"):
            assert await dm.search_session_words('"alpha"*', 5) == []
        assert "word search" in caplog.text
        # the error path itself: a missing index table must degrade to [], not raise
        await dm.db.execute("DROP TABLE IF EXISTS session_words")
        await dm.db.commit()
        caplog.clear()
        with caplog.at_level("WARNING"):
            assert await dm.search_session_words('"alpha"*', 5) == []
        assert "word search failed" in caplog.text
    finally:
        await close_store(dm)


# --- 3. semantic_search: words find what vectors rank last --------------------

class StubEmbedder:
    async def aencode(self, text):
        return vec_cos(1.0)


class Ctx:
    def __init__(self, persistence=None):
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
        self.models = SimpleNamespace(embedder=StubEmbedder(), reranker=None)
        self.persistence = persistence
        self.log_writer = None
        self.metrics = {}
        self.current_intent_vector = None

    def get_session_label(self, sid):
        if sid not in self.sid_to_id:
            label = self._next_session_label
            self._next_session_label += 1
            self.sid_to_id[sid] = label
            self.id_to_sid[label] = sid
        return self.sid_to_id[sid]

    def indexed(self, sb, ram=True):
        if sb.embedding is not None:
            self.session_index.add_items([sb.embedding], [self.get_session_label(sb.session_id)])
        else:
            self.get_session_label(sb.session_id)
        if ram:
            self.ram_index[sb.session_id] = sb
        return sb


@pytest.fixture
def identity(monkeypatch):
    async def fake(relevance, *args, **kwargs):
        return relevance
    monkeypatch.setattr(search_mod, "calculate_score", fake)


@pytest.mark.parametrize("query,target_text", [
    ("машину двигатель", "Отчёт по машине и двигателю"),
    ("quarterly ledger reconciliation", "quarterly ledger reconciliation notes"),
    ("машину ledger engine", "машина ledger engine"),
])
@pytest.mark.parametrize("target_in_ram", [True, False])
async def test_words_find_session_vectors_rank_last(store, identity, query, target_text,
                                                    target_in_ram):
    _, persistence = store
    winner = brief("winner", 1.0, text="unrelated winner notes", content_full="filler one")
    mid = brief("mid", 0.9, text="unrelated middle notes", content_full="filler two")
    target = brief("target", 0.0, text=target_text, content_full=target_text)
    await put(persistence, winner, mid, target)
    ctx = Ctx(persistence)
    ctx.indexed(winner)
    ctx.indexed(mid)
    ctx.indexed(target, ram=target_in_ram)  # vector-ranked last; k=2 excludes it from KNN
    results = await semantic_search(query, ctx, k=2, top_n=5)
    ids = [r.session_id for r in results]
    assert "target" in ids
    by_id = {r.session_id: r.score for r in results}
    assert by_id["target"] == pytest.approx(1.0)  # full word share, best bm25
    assert all(math.isfinite(r.score) for r in results)


async def test_word_hit_beats_old_vector_winners_with_real_scoring(store):
    _, persistence = store
    winner = brief("winner", 1.0, text="unrelated winner", age_days=30)
    target = brief("target", 0.0, text="quarterly ledger reconciliation")
    await put(persistence, winner, target)
    ctx = Ctx(persistence)
    ctx.indexed(winner)
    ctx.indexed(target, ram=False)
    results = await semantic_search("quarterly ledger reconciliation", ctx, k=1, top_n=5)
    assert [r.session_id for r in results][0] == "target"


@pytest.mark.parametrize("query", [
    '" * - ( ) : NEAR OR ^ \'',
    "!!! ??? ... ,,, ;;;",
    "a an to be of",
    " ".join(["word"] * 2500),
    "🚀🔥💥✨",
    "",
])
async def test_hostile_queries_never_raise(store, identity, query):
    _, persistence = store
    sb = brief("s1", 1.0, text="ordinary session words")
    await put(persistence, sb)
    ctx = Ctx(persistence)
    ctx.indexed(sb)
    results = await semantic_search(query, ctx, k=5, top_n=5)
    assert [r.session_id for r in results] == ["s1"]


async def test_partial_word_match_does_not_push_out_vector_winner(store, identity):
    _, persistence = store
    winner = brief("winner", 1.0, text="unrelated winner", content_full="nothing alike")
    far = brief("far", 0.0, text="ordinary far session", content_full="alpha only here")
    await put(persistence, winner, far)
    ctx = Ctx(persistence)
    ctx.indexed(winner)
    ctx.indexed(far)
    results = await semantic_search("alpha bravo charlie delta", ctx, k=2, top_n=2)
    assert [r.session_id for r in results] == ["winner", "far"]
    assert results[1].score == pytest.approx(1 / 16)  # share 1/4, squared
    assert results[0].score == pytest.approx(1.0)


async def test_empty_vector_index_still_finds_by_words(store, identity):
    _, persistence = store
    await put(persistence, brief("target", text="quarterly ledger reconciliation"))
    ctx = Ctx(persistence)  # nothing indexed at all
    assert ctx.session_index.get_current_count() == 0
    results = await semantic_search("ledger reconciliation", ctx, k=5, top_n=5)
    assert [r.session_id for r in results] == ["target"]
    assert results[0].score == pytest.approx(1.0)


async def test_word_only_session_without_embedding_is_finite(store, identity):
    _, persistence = store
    winner = brief("winner", 1.0, text="unrelated winner")
    target = brief("target", text="quarterly ledger reconciliation", embedding=False)
    await put(persistence, winner, target)
    ctx = Ctx(persistence)
    ctx.indexed(winner)
    ctx.indexed(target, ram=False)
    results = await semantic_search("quarterly ledger reconciliation", ctx, k=1, top_n=5)
    by_id = {r.session_id: r for r in results}
    assert "target" in by_id
    assert math.isfinite(by_id["target"].score)
    assert by_id["target"].score == pytest.approx(1.0)  # word relevance, closeness 0


async def test_semantic_search_works_without_persistence(identity):
    ctx = Ctx(None)
    ctx.indexed(brief("winner", 1.0, text="unrelated winner"))
    ctx.indexed(brief("wordonly", 0.0, text="quarterly ledger"), ram=True)
    results = await semantic_search("quarterly ledger", ctx, k=1, top_n=5)
    assert [r.session_id for r in results] == ["winner"]


async def test_session_found_by_both_not_duplicated(store, identity):
    _, persistence = store
    both = brief("both", 1.0, text="quarterly ledger reconciliation")
    other = brief("other", 0.9, text="unrelated notes")
    await put(persistence, both, other)
    ctx = Ctx(persistence)
    ctx.indexed(both)
    ctx.indexed(other)
    results = await semantic_search("quarterly ledger reconciliation", ctx, k=2, top_n=5)
    ids = [r.session_id for r in results]
    assert ids.count("both") == 1
    assert len(ids) == len(set(ids))


# --- 4. _closeness(distances, nearest) ----------------------------------------

def test_closeness_word_only_beyond_nearest_gets_zero():
    assert _closeness([0.1, 0.2, 1.0], nearest=2) == pytest.approx([1.0, 0.0, 0.0])


def test_closeness_word_only_is_clipped_to_one():
    out = _closeness([0.2, 0.3, 0.0], nearest=2)
    assert out == pytest.approx([1.0, 0.0, 1.0])
    assert np.all((out >= 0.0) & (out <= 1.0))


def test_closeness_default_nearest_is_all():
    assert _closeness([0.1, 0.2, 1.0]) == pytest.approx([1.0, 8 / 9, 0.0])


def test_closeness_nearest_zero_is_all_zero_no_nan():
    out = _closeness([2.0, 0.5], nearest=0)
    assert out == pytest.approx([0.0, 0.0])
    assert np.all(np.isfinite(out))


def test_closeness_single_nearest_and_equal_spread():
    assert _closeness([0.5, 0.9], nearest=1) == pytest.approx([1.0, 0.0])
    assert _closeness([0.5, 0.5, 0.9], nearest=2) == pytest.approx([1.0, 1.0, 0.0])


def test_distance_without_embedding_is_two_never_nan():
    q = vec_cos(1.0)
    assert _distance(q, brief("x", embedding=False)) == 2.0
    assert _distance(q, brief("x", 1.0)) == pytest.approx(0.0)
    assert _distance(q, brief("x", 0.0)) == pytest.approx(1.0)
    zero = brief("x", 1.0)
    zero.embedding = np.zeros(4, dtype=np.float32)
    assert _distance(q, zero) == 2.0


# --- 5. watchdog: only our own processes, only our HOME ------------------------

def _wait_exited(proc, timeout=0.9):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.01)
    return proc.poll() is not None


def _reap(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def _adapter_script(tmp_path):
    adapter_dir = tmp_path / "mnemostroma" / "integration"
    adapter_dir.mkdir(parents=True, exist_ok=True)
    script = adapter_dir / "mcp_stdio_adapter.py"
    script.write_text("import time\ntime.sleep(30)\n")
    return str(script)


def test_kill_spares_foreign_process(tmp_path):
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        pid_file = tmp_path / "daemon.pid"
        pid_file.write_text(str(foreign.pid))
        watchdog._kill(pid_file)
        assert not _wait_exited(foreign, timeout=0.3)
    finally:
        _reap(foreign)


def test_kill_kills_our_process(tmp_path):
    ours = subprocess.Popen([sys.executable, _adapter_script(tmp_path)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        pid_file = tmp_path / "daemon.pid"
        pid_file.write_text(str(ours.pid))
        watchdog._kill(pid_file)
        assert _wait_exited(ours)
    finally:
        _reap(ours)


def test_kill_spares_ours_cmdline_process_of_another_home(tmp_path):
    script = _adapter_script(tmp_path)
    env = dict(os.environ, HOME="/tmp/other-home-for-watchdog-test")
    proc = subprocess.Popen([sys.executable, script], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        pid_file = tmp_path / "daemon.pid"
        pid_file.write_text(str(proc.pid))
        watchdog._kill(pid_file)
        assert not _wait_exited(proc, timeout=0.3)
    finally:
        _reap(proc)


def test_check_stale_adapters_ignores_other_home(tmp_path):
    script = _adapter_script(tmp_path)

    def spawn(home):
        env = dict(os.environ, HOME=home)
        return subprocess.Popen([sys.executable, script], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    ours = spawn(str(Path.home()))
    foreign = spawn("/tmp/other-home-for-watchdog-test")
    procs = (ours, foreign)
    try:
        for proc in procs:
            os.kill(proc.pid, signal.SIGSTOP)
        deadline = time.monotonic() + 0.9
        while time.monotonic() < deadline:
            states = []
            for proc in procs:
                try:
                    states.append(Path(f"/proc/{proc.pid}/stat").read_text().split(")", 1)[1].split()[0])
                except OSError:
                    states.append("?")
            if all(s == "T" for s in states):
                break
            time.sleep(0.01)
        watchdog._stopped_adapters_seen_at.clear()
        try:
            watchdog._check_stale_adapters(0)
            assert _wait_exited(ours)
            assert not _wait_exited(foreign, timeout=0.3)
        finally:
            watchdog._stopped_adapters_seen_at.clear()
    finally:
        for proc in procs:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    os.kill(proc.pid, signal.SIGCONT)
                _reap(proc)
