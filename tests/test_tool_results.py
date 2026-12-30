# SPDX-License-Identifier: FSL-1.1-MIT
"""Results of tools: found by meaning, never taken for the user's own words."""
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from mnemostroma.conductor import Conductor
from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.memory.hnsw import MatrixSearch
from mnemostroma.observer.tool_results import store_tool_result
from mnemostroma.storage import sqlite as sqlite_module
from mnemostroma.storage.content_manager import ContentManager
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.tools.content import content_raw, content_search

TEXT = 'WebFetch {"url": "https://x.example"}\n\nМы решили: берём порт 5433. Token sk-ant-api03-' + "A" * 93 + "AA"


class Embedder:
    tokenizer = None

    async def aencode(self, text):
        vector = np.zeros(384, dtype=np.float32)
        vector[len(str(text)) % 384] = 1
        return vector


@pytest.fixture
async def ctx(tmp_path):
    db = await init_db(tmp_path / "m.db")
    ctx = SystemContext(config=Config.load(Path(sqlite_module.__file__).parent.parent / "config_default.json"), db=db)
    manager = DatabaseManager(db, ctx.config, ctx)
    ctx.persistence = PersistenceLayer(manager)
    ctx.models = SimpleNamespace(content_embedder=Embedder(), embedder=Embedder())
    ctx.content_index = MatrixSearch(dim=384, max_elements=100)
    ctx.content = ContentManager(ctx)
    yield ctx
    await db.close()


async def count(ctx, table):
    async with ctx.db.execute(f"SELECT count(*) FROM {table}") as rows:
        return (await rows.fetchone())[0]


async def test_a_result_is_content_and_nothing_else(ctx):
    conductor = Conductor()
    conductor.ctx = ctx
    for _ in range(2):  # delivered twice
        await conductor.observe_and_store("claude-e1/toolu_1", TEXT, role="tool", project_id="/work", observed_at=1.0)
        ctx.content.blocks.clear()
    assert [await count(ctx, t) for t in ("content_blocks", "content_versions", "sessions", "anchors")] == [1, 1, 0, 0]
    assert not ctx.ram_index and not ctx.content.blocks

    found, = await content_search("порт", ctx)
    assert found["content_id"] == "toolu_1" and found["session_id"] == "claude-e1"
    assert found["content_type"] == "tool_result" and found["content_tags"] == ["tool:WebFetch"]
    raw = str(await content_raw("toolu_1", ctx))
    assert "порт 5433" in raw and "AAAAAA" not in raw


async def test_only_the_newest_vectors_are_loaded(ctx, monkeypatch):
    for n in range(4):
        await store_tool_result(ctx, f"e/t{n}", f"Bash {n} {'x' * n}")
    await ctx.persistence.flush()
    await ctx.db.execute("UPDATE content_versions SET created_at = CAST(substr(content_id, 2) AS INTEGER)")
    monkeypatch.setattr(sqlite_module, "_CONTENT_IN_MEMORY", 2)
    loaded = await DatabaseManager(ctx.db, ctx.config).get_all_content_embeddings(384)
    assert {c for c, _, _ in loaded} == {"t2", "t3"}


async def test_the_nearest_content_comes_first(ctx):
    """The database returned what was found in its own order, and the best was cut off."""
    for length in (40, 30, 20, 10):  # Embedder: the vector depends on the length of a text
        await ctx.content.save(content_id=f"c{length}", text="x" * length, content_type="text", session_id="s")
    await ctx.persistence.flush()
    for length in (10, 20, 30, 40):
        found = await content_search("q" * length, ctx, top_k=1)
        assert [f["content_id"] for f in found] == [f"c{length}"]
