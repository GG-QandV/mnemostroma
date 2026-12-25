# SPDX-License-Identifier: FSL-1.1-MIT
"""Мультивекторный индекс: метки, хранилище, вытеснение (E-2, D2/D3).

Поиск уже умел несколько меток на сессию — он дедуплицирует по `session_id`
(`memory/search.py:55`). Не умели две вещи: раздавать эти метки и хранить векторы.
Здесь проверяется, что метки не сталкиваются и не переживают вытеснение: оставленная
метка означает, что вытесненный текст продолжает отвечать на поиск.
"""
import unittest
from pathlib import Path

import numpy as np

from mnemostroma.config import Config
from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.storage.sqlite import DatabaseManager, init_db

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _Ctx:
    """Минимальный контекст с теми же полями и методами, что у SystemContext."""

    def __init__(self):
        from mnemostroma.core import SystemContext

        self.sid_to_id = {}
        self.id_to_sid = {}
        self.sid_to_chunk_labels = {}
        self._next_session_label = 0
        self.allocate_chunk_label = SystemContext.allocate_chunk_label.__get__(self)
        self.release_session_labels = SystemContext.release_session_labels.__get__(self)
        self.get_session_label = SystemContext.get_session_label.__get__(self)


# ── Метки ────────────────────────────────────────────────────────────────────

def test_chunk_labels_do_not_collide_with_summary_labels():
    ctx = _Ctx()
    summary = ctx.get_session_label("s1")
    ctx.sid_to_id["s1"] = summary
    ctx.id_to_sid[summary] = "s1"
    ctx._next_session_label = summary + 1

    labels = [ctx.allocate_chunk_label("s1") for _ in range(3)]
    assert len(set(labels)) == 3
    assert summary not in labels


def test_chunk_labels_map_back_to_the_session():
    """Обратная карта — то, на чём держится дедупликация в поиске."""
    ctx = _Ctx()
    label = ctx.allocate_chunk_label("s1")
    assert ctx.id_to_sid[label] == "s1"


def test_sid_to_id_stays_one_to_one():
    """sid_to_id — это метка саммари; остальной код понимает под ней именно её."""
    ctx = _Ctx()
    ctx.sid_to_id["s1"] = 0
    ctx.id_to_sid[0] = "s1"
    ctx._next_session_label = 1
    ctx.allocate_chunk_label("s1")
    assert ctx.sid_to_id["s1"] == 0


def test_release_drops_summary_and_chunks():
    ctx = _Ctx()
    ctx.sid_to_id["s1"] = 0
    ctx.id_to_sid[0] = "s1"
    ctx._next_session_label = 1
    chunks = [ctx.allocate_chunk_label("s1") for _ in range(2)]

    dropped = ctx.release_session_labels("s1")

    assert set(dropped) == {0, *chunks}
    assert ctx.id_to_sid == {}
    assert ctx.sid_to_id == {}
    assert "s1" not in ctx.sid_to_chunk_labels


def test_release_of_unknown_session_is_harmless():
    assert _Ctx().release_session_labels("нет такой") == []


def test_release_leaves_other_sessions_alone():
    ctx = _Ctx()
    for sid in ("s1", "s2"):
        ctx.sid_to_id[sid] = ctx._next_session_label
        ctx.id_to_sid[ctx._next_session_label] = sid
        ctx._next_session_label += 1
        ctx.allocate_chunk_label(sid)

    ctx.release_session_labels("s1")

    assert "s2" in ctx.sid_to_id
    assert len(ctx.sid_to_chunk_labels["s2"]) == 1
    assert all(sid == "s2" for sid in ctx.id_to_sid.values())


# ── Хранилище ────────────────────────────────────────────────────────────────

class TestChunkVectorStorage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await init_db(":memory:")
        self.config = Config.load(PROJECT_ROOT / "config.json")
        self.dm = DatabaseManager(self.db, self.config)

    async def asyncTearDown(self):
        await self.db.close()

    async def test_roundtrip(self):
        vectors = [np.full(384, i, dtype=np.float16) for i in range(3)]
        await self.dm.save_chunk_vectors("s1", vectors, dim=384)

        rows = await self.dm.get_all_chunk_vectors(384)

        assert [sid for sid, _, _ in rows] == ["s1"] * 3
        assert [idx for _, idx, _ in rows] == [0, 1, 2]
        assert np.array_equal(rows[2][2], vectors[2])

    async def test_save_replaces_previous_vectors(self):
        """Переэмбеддинг не должен оставлять векторы прежнего текста в индексе."""
        await self.dm.save_chunk_vectors("s1", [np.ones(384, dtype=np.float16)] * 5, 384)
        await self.dm.save_chunk_vectors("s1", [np.zeros(384, dtype=np.float16)], 384)

        rows = await self.dm.get_all_chunk_vectors(384)
        assert len(rows) == 1
        assert rows[0][2].sum() == 0

    async def test_empty_list_clears(self):
        await self.dm.save_chunk_vectors("s1", [np.ones(384, dtype=np.float16)], 384)
        await self.dm.save_chunk_vectors("s1", [], 384)
        assert await self.dm.get_all_chunk_vectors(384) == []

    async def test_dimension_mismatch_is_skipped_not_returned(self):
        """Вектор чужой размерности несравним; молча отдать его — испортить поиск."""
        await self.dm.save_chunk_vectors("s1", [np.ones(128, dtype=np.float16)], dim=128)
        assert await self.dm.get_all_chunk_vectors(384) == []

    async def test_deleting_a_session_removes_its_chunk_vectors(self):
        """Иначе они гидрируются при следующем старте и отвечают за несуществующую сессию."""
        await self.db.execute(
            "INSERT INTO sessions (session_id, brief) VALUES (?, ?)", ("s1", "b")
        )
        await self.db.commit()
        await self.dm.save_chunk_vectors("s1", [np.ones(384, dtype=np.float16)], 384)

        await self.dm.delete_session("s1")

        assert await self.dm.get_all_chunk_vectors(384) == []


# ── Перестроение индекса после вытеснения ────────────────────────────────────

def test_rebuild_restores_chunk_vectors():
    """Перестроение синхронно и до диска не дотянется — векторы держатся на брифе."""
    from mnemostroma.memory.dissolver import _rebuild_session_index
    from mnemostroma.memory.hnsw import MatrixSearch

    ctx = _Ctx()
    ctx.session_index = MatrixSearch(dim=8)
    sb = SessionBrief(
        session_id="s1", brief="b", tags=[], importance="background",
        score=0.5, resolution=1.0, created_at=0,
        embedding=np.ones(8, dtype=np.float16),
    )
    sb.chunk_vectors = [np.full(8, 2, dtype=np.float16), np.full(8, 3, dtype=np.float16)]
    ctx.ram_index = {"s1": sb}

    _rebuild_session_index(ctx)

    assert ctx.session_index.get_current_count() == 3      # саммари + два чанка
    assert len(ctx.sid_to_chunk_labels["s1"]) == 2
    assert all(sid == "s1" for sid in ctx.id_to_sid.values())


# ── Конвейер: чанки доходят до индекса и до диска ────────────────────────────

class _Embedder:
    """Кодировщик, у которого вектор зависит от текста — иначе чанки неразличимы."""

    dim = 8

    class _Tok:
        class _Enc:
            def __init__(self, ids):
                self.ids = ids

        def encode(self, text, add_special_tokens=True):
            return self._Enc(text.split())

    tokenizer = _Tok()

    async def aencode(self, text):
        rng = np.random.default_rng(abs(hash(text)) % (2**32))
        return rng.random(8).astype(np.float32)


def _pctx(text):
    from mnemostroma.observer.steps.base import PipelineContext

    class _Event:
        role = "user"

        def __init__(self, text):
            self.text = text

    class _Models:
        embedder = _Embedder()

    ctx = _Ctx()
    ctx.models = _Models()
    ctx.metrics = {}
    return PipelineContext(ctx=ctx, event=_Event(text))


def test_short_text_produces_no_chunk_vectors():
    """Для короткого текста чанковый вектор дублировал бы вектор сессии."""
    import asyncio

    from mnemostroma.observer.steps.embed_step import EmbedStep

    pctx = asyncio.run(EmbedStep().run(_pctx("короткая заметка про базу")))

    assert pctx.embedding is not None
    assert "chunk_vectors_f32" not in pctx.metadata


def test_long_text_produces_chunk_vectors():
    import asyncio

    from mnemostroma.observer.steps.embed_step import EmbedStep

    text = "\n\n".join(f"абзац{i} " + "слово " * 100 for i in range(6))
    pctx = asyncio.run(EmbedStep().run(_pctx(text)))

    vectors = pctx.metadata["chunk_vectors_f32"]
    assert len(vectors) > 1
    assert all(v.shape == (8,) for v in vectors)


def test_session_vector_stays_the_aggregate():
    """Continuation, conflict и скоринг читают его — смысл меняться не должен."""
    import asyncio

    from mnemostroma.observer.steps.embed_step import EmbedStep

    text = "\n\n".join(f"абзац{i} " + "слово " * 100 for i in range(4))
    pctx = asyncio.run(EmbedStep().run(_pctx(text)))

    expected = np.mean(pctx.metadata["chunk_vectors_f32"], axis=0)
    expected = expected / np.linalg.norm(expected)
    assert np.allclose(pctx.metadata["embedding_f32"], expected, atol=1e-6)


def test_chunk_cap_is_enforced_and_visible():
    """Обрезка хвоста — это тот самый дефект, который чинится; молчать о ней нельзя."""
    import asyncio

    from mnemostroma.observer.steps import embed_step

    text = "\n\n".join(f"абзац{i} " + "слово " * 200 for i in range(80))
    pctx = asyncio.run(embed_step.EmbedStep().run(_pctx(text)))

    assert len(pctx.metadata["chunk_vectors_f32"]) == embed_step.MAX_CHUNKS_PER_SESSION
    assert pctx.ctx.metrics["chunk_cap_hits"] == 1


def test_indexing_chunks_gives_each_its_own_label():
    from mnemostroma.memory.hnsw import MatrixSearch
    from mnemostroma.observer.steps.persist_step import _index_chunk_vectors

    ctx = _Ctx()
    ctx.session_index = MatrixSearch(dim=8)
    vectors = [np.full(8, i, dtype=np.float32) for i in range(3)]

    _index_chunk_vectors(ctx, "s1", vectors)

    assert ctx.session_index.get_current_count() == 3
    assert len(set(ctx.sid_to_chunk_labels["s1"])) == 3


def test_indexing_without_vectors_is_a_no_op():
    from mnemostroma.memory.hnsw import MatrixSearch
    from mnemostroma.observer.steps.persist_step import _index_chunk_vectors

    ctx = _Ctx()
    ctx.session_index = MatrixSearch(dim=8)
    _index_chunk_vectors(ctx, "s1", [])
    assert ctx.session_index.get_current_count() == 0
    assert ctx.sid_to_chunk_labels == {}
