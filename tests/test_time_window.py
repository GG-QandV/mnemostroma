"""Search and recent notes between two dates."""
import time
from pathlib import Path

import pytest

from mnemostroma.adapters.sqlite.session_repo import SessionRepo
from mnemostroma.conductor import Conductor
from mnemostroma.memory.hnsw import MatrixSearch
from mnemostroma.memory.search import semantic_search
from mnemostroma.tool_args import ToolArgumentError
from mnemostroma.tools.read import ctx_recent, ctx_semantic
from mnemostroma.tools.time_utils import parse_window

from test_word_search import Ctx, brief, put, store  # noqa: F401

DAY = 86400


def day(back):
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - back * DAY))


def test_both_days_are_included():
    lo, hi = parse_window("2026-12-14", "2026-12-15")
    assert time.localtime(lo)[:6] == (2026, 12, 14, 0, 0, 0)
    assert time.localtime(hi)[:6] == (2026, 12, 16, 0, 0, 0)
    assert parse_window(None, None) is None
    assert parse_window("2026-12-14", None)[1] > time.time()
    assert parse_window(None, "2026-12-14")[0] == 0


@pytest.mark.parametrize("bad", [("yesterday", None), (None, "14 декабря"), ("2026-12-15", "2026-12-14")])
def test_a_wrong_date_is_said(bad):
    with pytest.raises(ValueError):
        parse_window(*bad)


def test_vector_search_among_the_allowed():
    index = MatrixSearch(dim=2)
    index.add_items([[1, 0], [0.9, 0.1], [0, 1]], [1, 2, 3])
    assert index.knn_query([1, 0], k=3)[0] == [1, 2, 3]
    assert index.knn_query([1, 0], k=3, allowed={2, 3})[0] == [2, 3]
    assert index.knn_query([1, 0], k=3, allowed=set()) == ([], [])


@pytest.fixture
async def notes(store):  # noqa: F811
    _, layer = store
    ctx = Ctx(layer)
    ctx.session_repo = SessionRepo(layer._db)
    ctx.feedback_tracker = None
    made = [brief(f"back{n}", 1.0 - n / 100, text="ledger reconciliation report", age_days=n) for n in (0, 1, 10, 11, 40)]
    await put(layer, *made)
    for sb in made:
        ctx.indexed(sb, ram=sb.session_id in ("back0", "back10"))
    return ctx


async def ids(found):
    return {r["session_id"] if isinstance(r, dict) else r.session_id for r in found}


async def test_only_notes_of_these_days(notes):
    assert len(await semantic_search("ledger report", notes)) == 5
    assert await ids(await ctx_semantic("ledger report", notes, after=day(11), before=day(10))) == {"back10", "back11"}
    assert await ids(await ctx_semantic("ledger report", notes, after=day(1))) == {"back0", "back1"}
    assert await ids(await ctx_semantic("ledger report", notes, before=day(30))) == {"back40"}
    assert await ctx_semantic("ledger report", notes, after=day(25), before=day(20)) == []


async def test_a_note_not_yet_on_disk_counts(notes):
    fresh = brief("fresh", 1.0, text="ledger")
    notes.indexed(fresh)
    assert "fresh" in await ids(await ctx_semantic("ledger", notes, after=day(0)))


async def test_recent_between_dates(notes):
    assert await ids(await ctx_recent(notes, after=day(11), before=day(10))) == {"back10", "back11"}
    assert await ids(await ctx_recent(notes, days=2)) == {"back0", "back1"}


async def test_a_wrong_date_is_an_argument_error(notes):
    for tool in (ctx_recent(notes, after="soon"), ctx_semantic("ledger", notes, after="soon")):
        with pytest.raises(ToolArgumentError, match="after"):
            await tool


async def test_adapters_offer_the_dates():
    from mnemostroma.integration.mcp_stdio_adapter import _TOOLS
    for tool in _TOOLS:
        if tool["name"] in ("ctx_semantic", "ctx_recent"):
            assert {"after", "before"} <= tool["inputSchema"]["properties"].keys()


async def test_the_edges_of_the_day(notes):
    midnight = parse_window(day(5), None)[0]
    edges = {"last_second_before": -1, "first_second": 0, "last_second": DAY - 1, "next_midnight": DAY}
    made = []
    for name, offset in edges.items():
        sb = brief(name, 0.5, text="zebra")
        sb.created_at = int(midnight + offset)
        made.append(sb)
    await put(notes.persistence, *made)
    for ram in (True, False):
        for sb in made:
            notes.ram_index.pop(sb.session_id, None)
            notes.indexed(sb, ram=ram)
        for query in ("zebra", "nothing in common"):  # by words, by vectors
            found = await ids(await ctx_semantic(query, notes, after=day(5), before=day(5)))
            assert found == {"first_second", "last_second"}, (ram, query)
    assert await ids(await ctx_recent(notes, after=day(5), before=day(5))) == {"first_second", "last_second"}


async def test_vectors_find_a_note_that_is_only_on_disk(notes):
    assert await ids(await ctx_semantic("nothing in common", notes, after=day(11), before=day(11))) == {"back11"}


async def test_recent_without_a_database(notes):
    notes.session_repo = None
    assert await ids(await ctx_recent(notes, after=day(10), before=day(10))) == {"back10"}


async def test_the_daemon_passes_the_dates_on(notes):
    conductor = Conductor()
    conductor.ctx = notes
    for tool, args in (("ctx_semantic", {"query": "ledger report"}), ("ctx_recent", {})):
        found = await conductor.dispatch(tool, {**args, "after": day(11), "before": day(10)})
        assert await ids(found) == {"back10", "back11"}, tool
        assert await ids(await conductor.dispatch(tool, {**args, "before": day(30)})) == {"back40"}, tool


async def test_the_guide_for_agents_knows_the_dates():
    conductor = Conductor()
    conductor.ctx = object()
    guide = (await conductor.dispatch("ctx_help", {}))["guide"]
    for tool in ("ctx_semantic", "ctx_recent"):
        line = next(x for x in guide.splitlines() if x.startswith(f"| `{tool}`"))
        assert "`after`" in line and "`before`" in line
    assert "20ms" not in guide
