"""Earlier decisions in a second block of the answer of content_search."""
import asyncio
import dataclasses
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

from mnemostroma.conductor import Conductor
from mnemostroma.config import ToolHintsConfig
from mnemostroma.integration import hint_block, mcp_http_adapter, mcp_oauth_adapter, mcp_sse_adapter, mcp_stdio_adapter
from mnemostroma.integration.hint_block import hint_for
from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.subconscious.anchor import Anchor
from mnemostroma.tools import hints as module
from mnemostroma.tools.hints import HEADER, ToolHints

ON = ToolHintsConfig(enabled=True)
OLD = 30 * 86400
QUERY = "redis cache billing latency"
BRIEF = "Decided: redis is the cache of billing because of latency"
RESULT = [{"content_id": "c1", "session_id": "block_owner", "project_id": None}]


@pytest.fixture
async def memory(tmp_path):
    db = await init_db(tmp_path / "t.db")
    dm = DatabaseManager(db, SimpleNamespace(storage=SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100)))
    dm.ctx = SimpleNamespace(metrics={}, log_writer=None)
    layer = PersistenceLayer(dm)

    async def add(sid, brief=BRIEF, *, kind="decision", age=OLD, project=None, body=None):
        at = int(time.time() - age)
        layer.enqueue_session(SessionBrief(session_id=sid, brief=brief, tags=[], importance="important", score=0.5,
                                           resolution=1.0, created_at=at, content_full=body or brief, project_id=project))
        if kind:
            await layer.save_anchor(Anchor(anchor_id=sid, session_id=sid, brief=brief, anchor_type=kind, key_facts=[],
                                           created_at=at, updated_at=at))
        await layer.flush()

    for i in range(12):  # so that words have a weight
        await add(f"noise{i}", f"ordinary note number {i} about the weather and lunch", kind=None)
    yield SimpleNamespace(add=add, ctx=SimpleNamespace(persistence=layer, config=SimpleNamespace(tool_hints=ON), log_writer=None))
    if dm._worker_task:
        dm._worker_task.cancel()
    await db.close()


def ask(memory, query=QUERY, seen=(), projects=(), **conf):
    memory.ctx.config.tool_hints = dataclasses.replace(ON, **conf)
    return ToolHints(memory.ctx).text("content_search", query, list(seen), list(projects))


async def test_shows_the_decision_with_date_and_id(memory):
    await memory.add("d1")
    day = time.strftime("%Y-%m-%d", time.localtime(int(time.time() - OLD)))
    assert await ask(memory) == f"{HEADER}\n- Decision, {day}, d1: {BRIEF}"


@pytest.mark.parametrize("change", [
    {"conf": {"enabled": False}}, {"conf": {"tools": []}},
    {"query": "redis cache"},  # two words say too little
    {"query": "kitchen garden summer holiday"},
    {"query": "redis kitchen garden summer holiday"},  # one word of five
    {"add": {"age": 3600}},  # this very conversation
    {"add": {"kind": "milestone"}}, {"add": {"project": "other"}, "projects": ["mine"]}, {"seen": ["d1"]},
])
async def test_no_hint(memory, change):
    await memory.add("d1", **change.get("add", {}))
    assert await ask(memory, change.get("query", QUERY), change.get("seen", ()), change.get("projects", ()),
                     **change.get("conf", {})) is None


@pytest.mark.parametrize("project", ["mine", None])
async def test_own_project_or_none_passes(memory, project):
    await memory.add("d1", project=project)
    assert await ask(memory, projects=["mine"])


async def test_a_copy_of_the_shown_note_is_not_news(memory):
    await memory.add("d1")
    await memory.add("d2")
    text = await ask(memory)
    assert text.count("\n- ") == 1
    assert await ask(memory, seen=["d1"]) is None


async def test_at_most_three_the_newest_first_and_short(memory):
    for i in range(5):
        await memory.add(f"d{i}", f"{'abcde'[i] * 9} {BRIEF} " + "x" * 300, age=OLD + i * 86400)
    text = await ask(memory)
    assert [line.split(", ")[2].split(":")[0] for line in text.splitlines()[1:]] == ["d0", "d1", "d2"][:text.count("\n- ")]
    assert len(text) <= 600
    assert text.count("\n- ") >= 2


async def test_no_more_than_asked_for_even_if_they_are_short(memory):
    for i in range(5):
        await memory.add(f"d{i}", f"{'abcde'[i] * 9} redis cache billing latency", age=OLD + i * 86400)
    assert (await ask(memory)).count("\n- ") == 3
    assert (await ask(memory, max_items=1)).count("\n- ") == 1


async def test_not_twice_within_the_hour(memory):
    await memory.add("d1")
    memory.ctx.config.tool_hints = ON
    hints = ToolHints(memory.ctx)
    assert await hints.text("content_search", QUERY, [], [])
    assert await hints.text("content_search", QUERY, [], []) is None
    memory.ctx.config.tool_hints = dataclasses.replace(ON, cooldown_sec=0)
    assert await hints.text("content_search", QUERY, [], [])


async def test_a_secret_is_masked(memory):
    await memory.add("d1", f"{BRIEF} password=Hunter2SecretValue99")
    text = await ask(memory)
    assert text and "Hunter2SecretValue99" not in text


async def test_slow_or_broken_memory_gives_no_hint_and_spends_no_cooldown(memory, monkeypatch, caplog):
    await memory.add("d1")
    memory.ctx.config.tool_hints = ON
    hints = ToolHints(memory.ctx)
    monkeypatch.setattr(module, "_BUDGET_SEC", 0.02)
    real = memory.ctx.persistence.load_decisions

    async def slow(chars):
        await asyncio.sleep(5)
    monkeypatch.setattr(memory.ctx.persistence, "load_decisions", slow)
    started = time.monotonic()
    assert await hints.text("content_search", QUERY, [], []) is None
    assert time.monotonic() - started < 1
    assert "no hints" in caplog.text
    monkeypatch.setattr(module, "_BUDGET_SEC", 5)
    monkeypatch.setattr(memory.ctx.persistence, "load_decisions", real)
    assert await hints.text("content_search", QUERY, [], [])


# ── the way to the client ────────────────────────────────────────────────

class Daemon:
    def __init__(self, result=RESULT, hint="HINT"):
        self.result, self.hint, self.asked = result, hint, []

    async def __call__(self, tool, args):
        self.asked.append((tool, args))
        if tool != "tool_hints":
            return self.result
        if isinstance(self.hint, Exception):
            raise self.hint
        return {"text": self.hint}

    dispatch = __call__


async def through(adapter, daemon, monkeypatch, tool="content_search", args=None):
    args = {"query": QUERY} if args is None else args
    if adapter == "stdio":
        monkeypatch.setattr(mcp_stdio_adapter, "_ipc_call", daemon)
        reply = await mcp_stdio_adapter._handle({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return [b["text"] for b in reply["result"]["content"]]
    module, embedded = {"sse": (mcp_sse_adapter, True), "http": (mcp_http_adapter, True), "sse-ipc": (mcp_sse_adapter, False),
                        "http-ipc": (mcp_http_adapter, False), "oauth": (mcp_oauth_adapter, False)}[adapter]
    if not embedded:
        monkeypatch.setattr(module, "safe_ipc_call", daemon)
    server = module._make_mcp_server(daemon) if embedded else module._make_mcp_server()
    reply = await server.request_handlers[CallToolRequest](
        CallToolRequest(method="tools/call", params=CallToolRequestParams(name=tool, arguments=args)))
    return [b.text for b in reply.root.content]


ADAPTERS = ["stdio", "sse", "http", "sse-ipc", "http-ipc", "oauth"]


@pytest.mark.parametrize("adapter", ADAPTERS)
async def test_second_block_and_the_first_unchanged(adapter, monkeypatch):
    with_hint = await through(adapter, Daemon(), monkeypatch)
    without = await through(adapter, Daemon(hint=None), monkeypatch)
    assert with_hint == [*without, "HINT"]
    assert json.loads(without[0]) == RESULT


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("daemon", [
    Daemon(result=[]), Daemon(result=None), Daemon(hint=RuntimeError("unknown tool: 'tool_hints'")), Daemon(hint=TimeoutError()),
], ids=["empty", "null", "old-daemon", "timeout"])
async def test_no_second_block(adapter, daemon, monkeypatch):
    assert len(await through(adapter, daemon, monkeypatch)) == 1


@pytest.mark.parametrize("adapter", ADAPTERS)
async def test_other_tools_are_not_even_asked_about(adapter, monkeypatch):
    daemon = Daemon()
    assert len(await through(adapter, daemon, monkeypatch, "ctx_semantic")) == 1
    assert [t for t, _ in daemon.asked] == ["ctx_semantic"]


async def test_a_slow_daemon_does_not_hold_the_answer(monkeypatch):
    monkeypatch.setattr(hint_block, "_WAIT_SEC", 0.02)

    async def slow(tool, args):
        await asyncio.sleep(5)
    assert await hint_for("content_search", {"query": "x"}, RESULT, slow) is None


async def test_what_is_asked(monkeypatch):
    daemon = Daemon()
    rows = [*RESULT, {"session_id": None, "project_id": "p1"}]
    await hint_for("content_search", {"query": "q"}, rows, daemon)
    await hint_for("content_search", {"query": "q", "project_id": "mine"}, rows, daemon)
    assert [a["projects"] for _, a in daemon.asked] == [["p1"], ["mine"]]
    assert daemon.asked[0][1]["seen"] == ["block_owner"]


async def test_the_daemon_answers_the_internal_request(memory):
    await memory.add("d1")
    conductor = Conductor()
    conductor.ctx = memory.ctx
    reply = await conductor.dispatch("tool_hints", {"tool": "content_search", "query": QUERY, "seen": [], "projects": []})
    assert reply["text"].startswith(HEADER)
    assert "tool_hints" not in {t["name"] for t in mcp_stdio_adapter._TOOLS}  # agents do not see it
    memory.ctx.config.tool_hints = ToolHintsConfig()
    conductor._hints = None
    assert (await conductor.dispatch("tool_hints", {"tool": "content_search", "query": QUERY}))["text"] is None


def test_off_unless_switched_on():
    from pathlib import Path

    from mnemostroma.config import Config
    root = Path(__file__).resolve().parents[1]
    assert Config.load(root / "src/mnemostroma/config_default.json").tool_hints == ToolHintsConfig()
    assert Config.load(root / "config.json").tool_hints.enabled is False  # a file from before
