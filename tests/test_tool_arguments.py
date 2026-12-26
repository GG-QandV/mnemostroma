# SPDX-License-Identifier: FSL-1.1-MIT
"""What a tool schema promises is what Conductor.dispatch reads."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from mnemostroma import conductor as conductor_module
from mnemostroma.conductor import Conductor
from mnemostroma.integration.mcp_stdio_adapter import _TOOLS
from mnemostroma.tool_args import ToolArgumentError
from mnemostroma.tools import admin, content, read

# Read for project scoping, on purpose not offered to MCP clients.
INTERNAL = {"project_id", "cross_project"}


class RecordingArgs(dict):
    def __init__(self, *args):
        super().__init__(*args)
        self.read: set[str] = set()

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)


@pytest.fixture
def conductor():
    instance = Conductor.__new__(Conductor)
    instance.ctx = MagicMock()
    return instance


@pytest.mark.parametrize("tool", _TOOLS, ids=lambda t: t["name"])
async def test_dispatch_reads_exactly_the_arguments_of_the_schema(tool, conductor, monkeypatch):
    name, schema = tool["name"], tool["inputSchema"]
    for module in (read, content, admin):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, AsyncMock(return_value={}))
    monkeypatch.setattr(conductor_module, "validate_tool_args", lambda *_: None)
    args = RecordingArgs({key: "x" for key in schema.get("required", ())})
    await conductor.dispatch(name, args)
    assert args.read - INTERNAL == set(schema.get("properties", {})) - INTERNAL


@pytest.mark.parametrize("given, expected", [({"top_k": 1}, 1), ({"top_k": 30}, 30), ({}, 5), ({"top_k": None}, 5)])
async def test_content_search_gets_top_k(given, expected, conductor, monkeypatch):
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(content, "content_search", search)
    await conductor.dispatch("content_search", {"query": "q", **given})
    assert search.await_args.kwargs["top_k"] == expected


@pytest.mark.parametrize("value", [0, -1, "1", 1.5])
async def test_a_wrong_top_k_is_refused(value, conductor):
    with pytest.raises(ToolArgumentError, match="top_k"):
        await conductor.dispatch("content_search", {"query": "q", "top_k": value})


@pytest.mark.parametrize("top_k, candidates", [(1, 4), (20, 50), (60, 60)])
async def test_enough_candidates_are_taken_from_the_index(top_k, candidates):
    ctx = MagicMock()
    ctx.index_lock = AsyncMock()
    ctx.models.content_embedder.aencode = AsyncMock(return_value=[0.0, 1.0])
    ctx.content_index.get_current_count.return_value = 100
    ctx.content_index.knn_query.return_value = ([], [])
    ctx.log_writer = None
    await content.content_search("q", ctx, top_k=top_k)
    assert ctx.content_index.knn_query.call_args.kwargs["k"] == candidates
