# SPDX-License-Identifier: FSL-1.1-MIT
"""The second block of a tool answer: hints from memory. The first block never changes.

An adapter asks for it after it has the result, with an internal request of its own, so
the way of the result itself stays as it was. A daemon from before the update refuses the
request, and the answer goes out without a hint.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger("mnemostroma.integration.hints")

HINTED_TOOLS = frozenset({"content_search"})
_WAIT_SEC = 1.0


async def hint_for(
    tool: str, args: dict[str, Any], result: Any, ask: Callable[[str, dict[str, Any]], Awaitable[Any]],
) -> str | None:
    """Text for a second block, or None. ``ask`` sends a request to the daemon."""
    if tool not in HINTED_TOOLS or not isinstance(result, list) or not result:
        return None
    found = [r for r in result if isinstance(r, dict)]
    project = args.get("project_id")
    try:
        reply = await asyncio.wait_for(ask("tool_hints", {
            "tool": tool,
            "query": args["query"],
            "seen": [r["session_id"] for r in found if r.get("session_id")],
            "projects": [project] if project else sorted({r["project_id"] for r in found if r.get("project_id")}),
        }), _WAIT_SEC)
        return (reply or {}).get("text") or None
    except Exception as e:  # a hint is never worth a failed answer
        logger.info("no hints for %s: %s", tool, type(e).__name__)
        return None
