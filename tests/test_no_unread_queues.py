"""What the observer collects has a reader or a limit."""
import dataclasses
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.observer.pipeline import observer_pipeline
from mnemostroma.tools.read import ctx_active

CONFIG = Config.load(Path(__file__).resolve().parents[1] / "config.json")
TEXT = "Decided: the principle is to deploy production from version v{0}.0.1 only, see https://example.com/v{0}"


def make_ctx(**sections):
    models = MagicMock(reranker=None, content_embedder=None, ner=None)
    models.embedder.aencode = AsyncMock(return_value=np.ones(384, dtype=np.float32) / np.sqrt(384))
    return SystemContext(
        config=dataclasses.replace(CONFIG, **sections), ram_index={}, session_index=MagicMock(get_current_count=MagicMock(return_value=0)),
        content_index=None, db=None, models=models, urgency_index={}, metrics={}, id_to_sid={}, sid_to_id={}, log_writer=None,
        content=None, dissolver=None, persistence=MagicMock(save_anchor=AsyncMock(), insert_session_steps=AsyncMock()),
    )


@pytest.fixture
def everything_on():
    return {name: dataclasses.replace(getattr(CONFIG, name), enabled=True)
            for name in ("anchor_guardian", "open_loop", "associative_surfacing", "precision_guard")}


async def test_nothing_piles_up_without_a_reader(everything_on):
    ctx = make_ctx(**everything_on)
    sizes = []
    for i in range(60):
        await observer_pipeline(TEXT.format(i), "same_session", ctx)  # one note, so every index keeps its size
        sizes.append({f.name: len(v) for f in dataclasses.fields(ctx)
                      if isinstance(v := getattr(ctx, f.name), (list, dict, deque)) and f.name != "metrics"})
    grown = {k: (sizes[4][k], sizes[-1][k]) for k in sizes[-1] if sizes[-1][k] > sizes[4][k] and k != "step_logs"}
    assert grown == {}


async def test_signals_nobody_takes_are_limited():
    ctx = make_ctx()
    for i in range(200):
        ctx.subconscious_signals.append({"signal": "caution", "score": i})
    assert [s["score"] for s in ctx.subconscious_signals] == list(range(150, 200))


@pytest.mark.parametrize("enabled", [True, False])
async def test_exact_values_still_go_to_the_log_of_values(enabled):
    ctx = make_ctx(precision_guard=dataclasses.replace(CONFIG.precision_guard, enabled=enabled))
    sb = await observer_pipeline(TEXT.format(7), "s1", ctx)
    values = {p["value"] for p in getattr(sb, "precision_items", None) or []}
    assert ("https://example.com/v7" in values) is enabled
    assert ctx.persistence.enqueue_session.call_args.args[0] is sb


async def test_ctx_active_keeps_its_other_fields(everything_on):
    ctx = make_ctx(**everything_on)
    for i in range(3):  # the version differs from the one before
        await observer_pipeline(TEXT.format(i), f"s{i}", ctx)
    reply = await ctx_active(ctx)
    assert {"intent_summary", "active_variables", "urgency_active", "ram_mb", "session_count"} <= reply.keys()
    assert not reply.keys() & {"precision_warnings", "conflict_warnings", "surfaced", "open_loops"}
