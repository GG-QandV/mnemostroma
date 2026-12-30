# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import json
import logging
import time
from typing import Any

import aiosqlite

from ..core.redact import mask_secrets

logger = logging.getLogger("mnemostroma.logging")

_CLEANUP_BATCH = 10_000  # rows deleted at once; new entries are written in between

class LogWriter:
    """Async structured log writer to logs.db."""

    def __init__(self, db_path: str, queue_size: int = 1000):
        self.db_path = db_path
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        self._db: aiosqlite.Connection | None = None
        self._task: asyncio.Task | None = None
        self._running = False
        self._flush_count = 0
        # One connection, several writers: VACUUM fails inside another's transaction.
        self._write_lock = asyncio.Lock()

    async def start(self):
        """Initialize DB and start flush worker."""
        self._db = await aiosqlite.connect(self.db_path)
        async with self._db.execute("PRAGMA journal_mode=WAL") as cur:
            await cur.fetchall()
        async with self._db.execute("PRAGMA synchronous=NORMAL") as cur:
            await cur.fetchall()
        
        await self._db.execute("""
        CREATE TABLE IF NOT EXISTS onnx_logs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          INTEGER NOT NULL,          -- unix timestamp milliseconds
            component   TEXT NOT NULL,             -- "observer.filter", "tuner.conflict"
            event       TEXT NOT NULL,             -- "classify", "extract", "encode"
            data        TEXT NOT NULL,             -- JSON
            latency_ms  REAL DEFAULT 0.0,          -- component execution time
            session_id  TEXT,                       -- session identifier (if any)
            level       TEXT DEFAULT 'INFO'         -- INFO / WARNING / ERROR
        );
        """)
        
        # Indices
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_logs_ts ON onnx_logs(ts);")
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_logs_component ON onnx_logs(component);")
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_logs_session ON onnx_logs(session_id);")

        # GAP 3: dissolution_log — eviction telemetry (P1 DDL, logging_checklist.md)
        await self._db.execute("""
        CREATE TABLE IF NOT EXISTS dissolution_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            INTEGER NOT NULL,       -- unix ms
            session_id    TEXT,                   -- evicted session or NULL for batch
            evicted_count INTEGER NOT NULL DEFAULT 0,
            ram_after     INTEGER NOT NULL DEFAULT 0
        )
        """)
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_dissolution_ts ON dissolution_log(ts)"
        )
        # Hourly sizes for the growth forecast, which reads them from this database.
        await self._db.execute(
            "CREATE TABLE IF NOT EXISTS db_snapshots "
            "(ts INTEGER NOT NULL, db_size_mb REAL NOT NULL, logs_size_mb REAL NOT NULL)"
        )

        await self._db.commit()
        self._running = True
        self._task = asyncio.create_task(self._flush_loop())
        logger.info(f"LogWriter started at {self.db_path}")

    def log_nowait(
        self,
        component: str,
        event: str,
        data: dict,
        latency_ms: float = 0.0,
        session_id: str | None = None,
        level: str = "INFO",
    ):
        """Put log entry into queue — sync, never blocks."""
        if not self._running:
            return
        entry = (
            int(time.time() * 1000),
            component,
            event,
            mask_secrets(json.dumps(data, ensure_ascii=False)),
            latency_ms,
            session_id,
            level,
        )
        try:
            self.queue.put_nowait(entry)
        except asyncio.QueueFull:
            logger.warning("LogWriter queue full (max=1000), dropping log entry")

    async def log(self, component, event, data, latency_ms=0.0, session_id=None, level="INFO"):
        """Backward-compat async wrapper — delegates to log_nowait."""
        self.log_nowait(component, event, data, latency_ms, session_id, level)

    async def _flush_loop(self):
        """Background worker to batch write logs."""
        while True:
            batch = []
            try:
                try:
                    entry = await asyncio.wait_for(self.queue.get(), timeout=2.0)
                    batch.append(entry)
                    while len(batch) < 100:
                        try:
                            batch.append(self.queue.get_nowait())
                        except asyncio.QueueEmpty:
                            break
                except TimeoutError:
                    if not self._running:
                        break
                    continue

                if batch and self._db:
                    async with self._write_lock:
                        await self._db.executemany(
                            "INSERT INTO onnx_logs (ts, component, event, data, latency_ms, session_id, level) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            batch
                        )
                        await self._db.commit()
                    for _ in range(len(batch)):
                        self.queue.task_done()
                    self._flush_count += len(batch)
                    if self._flush_count >= 5000:
                        self._flush_count = 0
                        try:
                            async with self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cur:
                                await cur.fetchall()
                        except Exception as e:
                            logger.warning(f"LogWriter checkpoint failed: {e}")

                # Check exit AFTER processing batch
                if not self._running and self.queue.empty():
                    break

            except asyncio.CancelledError:
                # Drain remaining before exit
                await self._drain_remaining()
                break
            except Exception as e:
                logger.error(f"LogWriter flush error: {e}")
                await asyncio.sleep(1)

    async def _drain_remaining(self):
        """Flush any remaining queue items before shutdown."""
        batch = []
        while not self.queue.empty():
            try:
                batch.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if batch and self._db:
            try:
                async with self._write_lock:
                    await self._db.executemany(
                        "INSERT INTO onnx_logs (ts, component, event, data, latency_ms, session_id, level) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        batch
                    )
                    await self._db.commit()
                for _ in range(len(batch)):
                    self.queue.task_done()
            except Exception as e:
                logger.error(f"LogWriter drain error: {e}")

    async def snapshot_db_sizes(self, db_size_mb: float, logs_size_mb: float) -> None:
        """Write a db size snapshot. Called by ConsolidationWorker every hour."""
        if self._db is None:
            return
        ts = int(time.time())
        async with self._write_lock:
            await self._db.execute(
                "INSERT INTO db_snapshots (ts, db_size_mb, logs_size_mb) VALUES (?, ?, ?)",
                (ts, db_size_mb, logs_size_mb),
            )
            await self._db.commit()

    async def cleanup(self, retention_days: int = 30) -> int:
        """Delete entries older than `retention_days`; returns how many were deleted."""
        if self._db is None:
            return 0
        cutoff = int((time.time() - retention_days * 86400) * 1000)
        deleted = 0
        for table in ("onnx_logs", "dissolution_log"):
            while True:
                async with self._write_lock:
                    async with self._db.execute(
                        f"DELETE FROM {table} WHERE id IN "
                        f"(SELECT id FROM {table} WHERE ts < ? LIMIT ?)",
                        (cutoff, _CLEANUP_BATCH),
                    ) as cur:
                        count = cur.rowcount
                    await self._db.commit()
                deleted += count
                if count < _CLEANUP_BATCH:
                    break
        await self._release_free_pages()
        if deleted:
            logger.info(f"LogWriter: {deleted} entries older than {retention_days} days deleted")
        return deleted

    async def _release_free_pages(self) -> None:
        """Give the disk space back once more than half of the file is empty."""
        async with self._write_lock:
            sizes = []
            for pragma in ("freelist_count", "page_count"):
                async with self._db.execute(f"PRAGMA {pragma}") as cur:
                    sizes.append((await cur.fetchone())[0])
            if sizes[0] * 2 > sizes[1]:
                await self._db.execute("VACUUM")
            async with self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cur:
                await cur.fetchall()

    async def stop(self):
        """Shutdown LogWriter gracefully."""
        if not self._running:
            return

        self._running = False
        logger.info("Stopping LogWriter...")

        # Let flush_loop exit naturally (it checks _running after timeout)
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError:
                logger.warning("LogWriter: flush loop did not exit in time, cancelling.")
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass

        # Close DB after flush_loop is fully done
        if self._db:
            try:
                await self._db.close()
            except Exception as e:
                logger.error(f"LogWriter db close error: {e}")
            self._db = None

        logger.info("LogWriter stopped.")

# Components always logged in "safe" mode (bootstrap, health, errors)
# GAP 1: tools.inject, experience.signal, dissolver.evict promoted to safe-mode
# so token telemetry and eviction events reach the DB regardless of log mode.
_SAFE_MODE_COMPONENTS = frozenset({
    "conductor.bootstrap",
    "conductor.health",
    "conductor.shutdown",
    "tools.inject",
    "experience.signal",
    "dissolver.evict",
})

async def log_event(
    ctx: Any,
    component: str,
    event: str,
    data: dict,
    latency_ms: float = 0.0,
    session_id: str | None = None,
    level: str = "INFO",
):
    """Global helper for fire-and-forget structured logging.

    Modes (config.logging.mode):
      "safe"  — only bootstrap/health/shutdown events + all ERROR level
      "debug" — all events (current behaviour, for alpha testers)
    """
    if not (hasattr(ctx, 'log_writer') and ctx.log_writer):
        return

    log_cfg = getattr(getattr(ctx, 'config', None), 'logging', None)
    if log_cfg is not None:
        if not log_cfg.enabled:
            return
        if log_cfg.mode == "safe":
            if component not in _SAFE_MODE_COMPONENTS and level != "ERROR":
                return

    ctx.log_writer.log_nowait(component, event, data, latency_ms, session_id, level)
