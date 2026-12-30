# SPDX-License-Identifier: FSL-1.1-MIT
"""What the tools of an agent brought back.

It is not said by the user or the agent: a page that reads "we decided" decides nothing.
So it gets no tags, anchors or conflicts and stays out of the recent sessions, which it
would push out of memory within hours. It is kept as content, found by meaning.

"""
from __future__ import annotations

from ..core import SystemContext
from ..core.redact import mask_secrets
from .pipeline import MAX_OBSERVE_CHARS

_TITLE_CHARS = 200


async def store_tool_result(ctx: SystemContext, key: str, text: str) -> None:
    """``key`` is ``<exchange>/<call>``. The same call is stored once."""
    exchange, _, call = key.rpartition("/")
    async with ctx.db.execute("SELECT 1 FROM content_blocks WHERE content_id = ?", (call,)) as rows:
        if await rows.fetchone():
            return
    text = mask_secrets(text[:MAX_OBSERVE_CHARS])
    title = text.split("\n", 1)[0]
    await ctx.content.save(
        content_id=call, text=text, content_type="tool_result", session_id=exchange,
        tags=[f"tool:{title.split(' ', 1)[0]}"], why_changed=title[:_TITLE_CHARS],
    )
    ctx.content.blocks.pop(call, None)  # never gets a second version
