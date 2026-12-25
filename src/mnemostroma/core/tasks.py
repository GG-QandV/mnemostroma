# SPDX-License-Identifier: FSL-1.1-MIT
"""Fire-and-forget asyncio tasks that are neither garbage-collected nor silent."""
import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger("mnemostroma.tasks")

_running: set[asyncio.Task] = set()  # the event loop itself keeps only weak references


def spawn(coro: Coroutine[Any, Any, Any], name: str | None = None) -> asyncio.Task:
    """Run ``coro`` in the background; a failure is logged."""
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _running.add(task)
    task.add_done_callback(_finished)
    return task


def _finished(task: asyncio.Task) -> None:
    _running.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("Background task %s failed", task.get_name(), exc_info=task.exception())
