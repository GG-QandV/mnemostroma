# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
import os
import signal
import sys
from typing import TYPE_CHECKING

import psutil

from mnemostroma.core.tasks import spawn

if TYPE_CHECKING:
    from mnemostroma.conductor import Conductor

logger = logging.getLogger(__name__)

def _terminate_group_children() -> None:
    """SIGTERM child processes that share our process group.

    Signalling the whole group would also hit this process (re-entering the
    handler) and unrelated siblings such as the parent shell's pipeline.
    Detached children (own session) are left running on purpose.
    """
    try:
        own_group = os.getpgrp()
        for child in psutil.Process().children(recursive=True):
            try:
                if os.getpgid(child.pid) == own_group:
                    child.terminate()
            except (ProcessLookupError, PermissionError, OSError, psutil.Error):
                continue
    except psutil.Error:
        pass


def register_signal_handlers(conductor: "Conductor") -> None:
    """Register OS signal handlers for graceful shutdown and out-of-band commands."""
    loop = asyncio.get_running_loop()
    
    # We cancel the current task representing the main daemon loop to trigger graceful shutdown.
    main_task = asyncio.current_task()

    if sys.platform != "win32":
        # Unix: add_signal_handler works on SelectorEventLoop
        shutting_down = False

        def handle_termination():
            nonlocal shutting_down
            if shutting_down:  # a repeated signal must not interrupt the flush
                return
            shutting_down = True
            logger.info("Graceful shutdown triggered via signal.")
            _terminate_group_children()
            if main_task:
                main_task.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handle_termination)

        # SIGUSR1 → flush write queue immediately
        if hasattr(signal, "SIGUSR1"):
            def _on_flush():
                ctx = conductor.ctx
                if ctx and ctx.persistence:
                    spawn(ctx.persistence.flush(), "sigusr1_flush")
                    logger.info("SIGUSR1: flush triggered")
            loop.add_signal_handler(signal.SIGUSR1, _on_flush)

        # SIGUSR2 → dump state (Hot/Warm layer)
        if hasattr(signal, "SIGUSR2"):
            def _on_dump():
                ctx = conductor.ctx
                if ctx:
                    from mnemostroma.tools.admin import ctx_dump
                    spawn(ctx_dump(ctx), "sigusr2_dump")
                    logger.info("SIGUSR2: dump triggered")
            loop.add_signal_handler(signal.SIGUSR2, _on_dump)
    else:
        # Windows: ProactorEventLoop does not support add_signal_handler.
        signal.signal(signal.SIGINT, lambda *_: main_task.cancel() if main_task else None)
