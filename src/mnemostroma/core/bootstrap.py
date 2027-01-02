# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
from pathlib import Path

from mnemostroma.conductor import Conductor
from mnemostroma.core.allocator import return_large_blocks
from mnemostroma.core.lifecycle import register_signal_handlers

logger = logging.getLogger(__name__)

async def bootstrap(
    config_path: str | Path,
    db_path: str | Path,
    model_dir: str | Path
) -> Conductor:
    """Bootstrap the daemon, initialize layers and spawn background workers."""
    return_large_blocks()
    conductor = Conductor()
    
    logger.info("Initializing Mnemostroma Daemon...")
    await conductor.start(
        config_path=config_path,
        db_path=db_path,
        model_dir=model_dir,
    )
    conductor.start_readers()
    
    register_signal_handlers(conductor)

    from mnemostroma.core.monitoring import run_background_workers
    reason = "error"
    try:
        # Blocks until the main task is cancelled by a termination signal.
        await run_background_workers(conductor)
    except asyncio.CancelledError:
        reason = "stop_requested"
        raise
    finally:
        # The caller never receives `conductor` on cancellation, so stop it here.
        await _stop_uninterruptible(conductor, reason)

    return conductor


async def _stop_uninterruptible(conductor: Conductor, reason: str) -> None:
    """Run conductor.stop() to completion even if this task is cancelled again."""
    stop_task = asyncio.ensure_future(conductor.stop(reason))
    while not stop_task.done():
        try:
            await asyncio.shield(stop_task)
        except asyncio.CancelledError:
            continue
    stop_task.result()
