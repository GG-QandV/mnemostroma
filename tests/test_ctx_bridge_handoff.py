# SPDX-License-Identifier: FSL-1.1-MIT
"""P-F: ctx_bridge handoff write — variant 1 (JSONL) + variant 2 (memory index).

Contract under test (SPEC-PF-bridge.md):
- no args        -> pure read (legacy summary, nothing written) — pinned by
                    test_tools_admin.py:228-268, must stay green unchanged;
- with args      -> handoff appended to bridges.jsonl next to db_path and the
                    response says so (handoff_saved / handoff_error — never
                    silent), conductor + MCP paths pass args through;
- variant 2      -> handoff also becomes a SessionBrief in RAM+HNSW and is
                    enqueued to SQLite, so the next session finds it.
"""
import asyncio
import json

import numpy as np
from unittest.mock import AsyncMock, MagicMock

from mnemostroma.tools.admin import ctx_bridge
from test_tools_admin import _MockCtx


def make_ctx(tmp_path):
    ctx = _MockCtx()
    ctx.db_path = str(tmp_path / "mnemostroma.db")
    # window eviction compares len(ram_index) against this (real int, not MagicMock)
    ctx.config.resources.session_window_size = 50
    ctx.index_lock = asyncio.Lock()
    ctx.models = None
    ctx.session_index = None
    ctx.persistence = None
    ctx.anchor_index = {}  # _evict_lowest_score (bridge.py:96) reads it
    ctx.session_repo = None  # call_tool() reads it before routing (mcp_server.py:237)
    return ctx


def make_ctx_indexed(tmp_path):
    """Variant-2 ctx: real embedder/index/persistence mocks wired in."""
    ctx = make_ctx(tmp_path)
    ctx.models = MagicMock()
    ctx.models.embedder = AsyncMock(return_value=np.ones(8, dtype=np.float16))
    ctx.session_index = MagicMock()
    ctx.persistence = MagicMock()
    return ctx


def read_lines(tmp_path):
    p = tmp_path / "bridges.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── variant 1: JSONL write ────────────────────────────────────────────────────

async def test_no_args_is_pure_read(tmp_path):
    ctx = make_ctx(tmp_path)
    result = await ctx_bridge(ctx)
    for key in ("intent_summary", "active_variables", "last_decisions",
                "open_issues", "urgency_active", "ram_sessions"):
        assert key in result, f"summary key {key} missing"
    assert "handoff_saved" not in result, "read-only call must not grow write keys"
    assert read_lines(tmp_path) == [], "read-only call must not write a file"


async def test_handoff_written_jsonl_append(tmp_path):
    ctx = make_ctx(tmp_path)
    r1 = await ctx_bridge(ctx, accomplished=["did A"], decisions=["dec1"], next_step="step 1")
    assert r1["handoff_saved"].endswith("bridges.jsonl")
    r2 = await ctx_bridge(ctx, next_step="step 2")
    assert r2["handoff_saved"].endswith("bridges.jsonl")

    lines = read_lines(tmp_path)
    assert len(lines) == 2, "append mode — second call must add a line, not truncate"
    assert lines[0]["source"] == "ctx_bridge"
    assert lines[0]["accomplished"] == ["did A"]
    assert lines[0]["decisions"] == ["dec1"]
    assert lines[0]["next_step"] == "step 1"
    assert lines[1]["next_step"] == "step 2"
    assert lines[0]["ts"].endswith("Z"), "ts is ISO UTC"
    assert "intent_summary" in r1, "summary keys stay alongside write keys"


async def test_dispatch_passes_args(tmp_path):
    """conductor.dispatch must forward args — dropping them was the bug."""
    from mnemostroma.conductor import Conductor
    ctx = make_ctx(tmp_path)
    c = Conductor.__new__(Conductor)
    c.ctx = ctx
    result = await c.dispatch("ctx_bridge", {"accomplished": ["via dispatch"], "next_step": "d-step"})
    lines = read_lines(tmp_path)
    assert len(lines) == 1, "args lost in dispatch -> no line (bug regression)"
    assert lines[0]["next_step"] == "d-step"
    assert lines[0]["accomplished"] == ["via dispatch"]
    assert "intent_summary" in result


async def test_empty_values_no_write(tmp_path):
    ctx = make_ctx(tmp_path)
    r = await ctx_bridge(ctx, accomplished=[], decisions=[""], next_step=" ")
    assert "handoff_saved" not in r, "empty payload = no handoff"
    assert read_lines(tmp_path) == []


async def test_write_error_surfaced_not_silent(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.db_path = "/proc/nonexistent-dir/db.sqlite"  # parent unwritable -> OSError
    r = await ctx_bridge(ctx, next_step="will fail")
    assert r["handoff_saved"] is None, "failed write must be visible"
    assert r.get("handoff_error"), "failure must carry handoff_error, not vanish"
    assert "intent_summary" in r, "summary still returned, no raise"


async def test_string_args_normalized(tmp_path):
    ctx = make_ctx(tmp_path)
    await ctx_bridge(ctx, accomplished="single string", next_step="s")
    lines = read_lines(tmp_path)
    assert lines[0]["accomplished"] == ["single string"], "bare string -> one-element list"


# ── MCP surface (schema + handler passthrough) ────────────────────────────────

async def test_mcp_schema_advertises_handoff_fields():
    from mnemostroma.integration.mcp_server import list_tools
    tools = {t.name: t for t in await list_tools()}
    props = tools["ctx_bridge"].inputSchema.get("properties", {})
    assert set(props) == {"accomplished", "decisions", "next_step"}


async def test_mcp_call_tool_passes_args(tmp_path, monkeypatch):
    from mnemostroma.integration import mcp_server
    ctx = make_ctx(tmp_path)
    fake = MagicMock()
    fake.ctx = ctx
    monkeypatch.setattr(mcp_server, "_conductor", fake)
    out = await mcp_server.call_tool("ctx_bridge", {"next_step": "mcp-step"})
    text = out[0].text
    lines = read_lines(tmp_path)
    assert len(lines) == 1 and lines[0]["next_step"] == "mcp-step", "MCP path dropped args"
    assert "intent_summary" in text


async def test_stdio_schema_advertises_handoff_fields():
    from mnemostroma.integration.mcp_stdio_adapter import _TOOLS
    tool = next(t for t in _TOOLS if t["name"] == "ctx_bridge")
    props = tool["inputSchema"].get("properties", {})
    assert set(props) == {"accomplished", "decisions", "next_step"}


# ── variant 2: handoff becomes a SessionBrief in RAM + HNSW + SQLite ────────

async def test_handoff_indexed_as_session(tmp_path):
    ctx = make_ctx_indexed(tmp_path)
    r = await ctx_bridge(ctx, accomplished=["did A"], decisions=["dec1"], next_step="continue P-F")

    sid = r.get("handoff_session_id")
    assert sid, "variant 2 must return handoff_session_id"
    assert sid.startswith("bridge-"), "id follows the bridge-* convention"

    sb = ctx.ram_index.get(sid)
    assert sb is not None, "handoff must live in ram_index"
    assert sb.tags == ["handoff", "bridge"], "findable via ctx_search tags=[handoff]"
    assert sb.importance == "critical"
    assert sb.brief.startswith("handoff:") and len(sb.brief) <= 50, "brief limit 50 chars"
    assert sb.embedding is not None and sb.embedding.dtype == np.float32
    assert sb.content_full and "continue P-F" in sb.content_full

    # HNSW + label maps (tools/bridge.py:74-80 pattern)
    ctx.session_index.add_items.assert_called_once()
    vec_arg, label_arg = ctx.session_index.add_items.call_args[0]
    assert label_arg == [ctx.sid_to_id[sid]], "label registered in sid_to_id"
    assert ctx.id_to_sid[label_arg[0]] == sid, "reverse map points back"

    # SQLite queue (persist_step.py:455-457)
    enqueued = ctx.persistence.enqueue_session.call_args[0][0]
    assert enqueued.session_id == sid

    # JSONL line from variant 1 still written
    lines = read_lines(tmp_path)
    assert len(lines) == 1 and lines[0]["next_step"] == "continue P-F"


async def test_indexing_degraded_without_embedder(tmp_path):
    """No embedder -> JSONL line stays, handoff_session_id is null, never a raise."""
    ctx = make_ctx(tmp_path)  # models = None
    r = await ctx_bridge(ctx, next_step="step")
    assert r["handoff_saved"] and r["handoff_saved"].endswith("bridges.jsonl")
    assert r.get("handoff_session_id") is None, "degraded must be visible, not absent"
    assert len(read_lines(tmp_path)) == 1, "JSONL write must not depend on indexing"


async def test_indexing_skipped_when_jsonl_write_fails(tmp_path):
    """Ordering: no indexing of a handoff that was never persisted."""
    ctx = make_ctx_indexed(tmp_path)
    ctx.db_path = "/proc/nonexistent-dir/db.sqlite"
    r = await ctx_bridge(ctx, next_step="will fail")
    assert r["handoff_saved"] is None and r.get("handoff_error")
    assert "handoff_session_id" not in r, "failed write -> no index entry"
    ctx.session_index.add_items.assert_not_called()
