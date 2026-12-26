# SPDX-License-Identifier: FSL-1.1-MIT
"""Automatic copies of the database: one a day, the last two are kept."""
import asyncio
import contextlib
import logging
import os
import re
import sqlite3
import time as _time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import SystemContext

logger = logging.getLogger("mnemostroma.backup")

KEEP = 2
_NAME = re.compile(r"mnemo_(\d{8}_\d{6})\.db")  # nothing else in the directory is ours to delete
_CHECK_SEC = 900  # the clock is looked at this often: a timer stands still while a laptop sleeps
_START_DELAY_SEC = 60  # not while the daemon is still loading
_RETRY_SEC = 3600


def _taken_at(copy: Path) -> float:
    return datetime.strptime(_NAME.fullmatch(copy.name)[1], "%Y%m%d_%H%M%S").timestamp()


def list_copies(directory: Path) -> list[Path]:
    """Automatic copies, the newest first."""
    found = []
    for path in directory.glob("mnemo_*.db"):
        with contextlib.suppress(TypeError, ValueError):  # not a name of ours
            found.append((_taken_at(path), path))
    return [path for _, path in sorted(found, reverse=True)]


def _count_sessions(copy: Path) -> int | None:
    """None if the copy cannot be read."""
    try:
        # immutable: reading must not leave -wal and -shm files next to the copy
        with contextlib.closing(sqlite3.connect(f"{copy.as_uri()}?immutable=1", uri=True)) as db:
            return db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    except sqlite3.Error as e:
        logger.warning("BackupWorker: unreadable copy %s: %s", copy.name, e)
        return None


def make_copy(db_path: Path, directory: Path) -> Path:
    """Copy the database and verify the copy. A damaged one raises and leaves nothing behind."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"mnemo_{datetime.now():%Y%m%d_%H%M%S}.db"
    part = target.with_suffix(".part")
    try:
        part.touch(mode=0o600)
        with contextlib.closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as src, \
                contextlib.closing(sqlite3.connect(part)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")  # one file, without -wal and -shm
            verdict = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if verdict != "ok":
                raise RuntimeError(f"the copy is damaged: {verdict}")
            dst.execute("SELECT COUNT(*) FROM sessions").fetchone()
        os.replace(part, target)
    finally:
        _remove(part)
    return target


def _remove(copy: Path) -> None:
    for name in (copy.name, f"{copy.name}-wal", f"{copy.name}-shm", f"{copy.name}-journal"):
        copy.with_name(name).unlink(missing_ok=True)


def evict(new: Path) -> list[Path]:
    """Leave ``new`` and one older copy; returns what was removed.

    The older one is the latest that can be read. If the database has suddenly lost most of
    its sessions, it is the fullest one: daily copies of an emptied database must not push
    out the last good copy.
    """
    older = [(copy, _count_sessions(copy)) for copy in list_copies(new.parent) if copy != new]
    readable = [(copy, count) for copy, count in older if count is not None]
    keep = {new, *(copy for copy, _ in readable[:KEEP - 1])}
    if readable:
        fullest, most = max(readable, key=lambda item: item[1])
        now = _count_sessions(new) or 0
        if now * 2 < most:
            keep = {new, fullest}
            logger.warning(
                "BackupWorker: the database has %d sessions, the copy %s has %d; that copy is kept",
                now, fullest.name, most,
            )
    removed = [copy for copy, _ in older if copy not in keep]
    for copy in removed:
        _remove(copy)
    for leftover in new.parent.glob("mnemo_*.part*"):  # the daemon was killed while copying
        leftover.unlink(missing_ok=True)
    return removed


class BackupWorker:
    """Copies the database when the last copy is older than the interval."""

    def __init__(self, ctx: "SystemContext"):
        self.ctx = ctx
        self._task: asyncio.Task | None = None
        self.interval_sec = getattr(ctx.config.storage, "backup_interval_hours", 24) * 3600
        self.directory = Path.home() / ".mnemostroma" / "backups"

    async def start(self) -> None:
        """Start the background loop."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name="backup_worker")
        logger.info("BackupWorker started (interval=%.1fh)", self.interval_sec / 3600)

    async def stop(self) -> None:
        """Stop the background loop."""
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
            logger.info("BackupWorker stopped")

    def _due_in(self) -> float:
        """Seconds until the next copy, by the clock and the last copy, not by our start."""
        now = _time.time()
        # A copy "from the future" (the clock was wrong once) must not stop the copying.
        last = max((t for t in map(_taken_at, list_copies(self.directory)) if t <= now), default=0)
        return max(last + self.interval_sec - now, 0)

    async def _loop(self) -> None:
        await asyncio.sleep(_START_DELAY_SEC)
        while True:
            pause = min(self._due_in(), _CHECK_SEC)
            if not pause:
                try:
                    await self._do_backup()
                    pause = _CHECK_SEC
                except Exception as e:
                    logger.error("BackupWorker: backup failed: %s", e, exc_info=True)
                    pause = _RETRY_SEC
            await asyncio.sleep(pause)

    async def _do_backup(self) -> None:
        """Save what is queued, copy, verify, and only then drop the oldest copy."""
        if self.ctx.persistence:
            await self.ctx.persistence.flush()
        db_path = Path(getattr(self.ctx, "db_path", None) or self.directory.parent / "mnemostroma.db").resolve()

        copy = await asyncio.to_thread(make_copy, db_path, self.directory)
        removed = await asyncio.to_thread(evict, copy)
        size_mb = copy.stat().st_size / (1024 * 1024)
        logger.info("BackupWorker: backup complete → %s (%.2f MB), removed: %s",
                    copy.name, size_mb, ", ".join(p.name for p in removed) or "nothing")
        await self._record(size_mb, db_path)

    async def _record(self, size_mb: float, db_path: Path) -> None:
        logs = db_path.parent / getattr(self.ctx.config.logging, "db_path", "logs.db")
        logs_mb = logs.stat().st_size / (1024 * 1024) if logs.exists() else 0.0
        try:
            await self.ctx.db.execute(
                "INSERT INTO db_snapshots (ts, db_size_mb, logs_size_mb) VALUES (?, ?, ?)",
                (int(_time.time()), round(size_mb, 2), round(logs_mb, 2)),
            )
            await self.ctx.db.commit()
        except Exception as e:
            logger.error("BackupWorker: failed to record snapshot metrics: %s", e)
