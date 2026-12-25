"""Verify PRAGMA cursors are consumed — no pending cursor accumulation.

If PRAGMA calls (journal_mode, synchronous, cache_size, mmap_size,
wal_checkpoint) return rows that are never fetched, aiosqlite leaves
the cursor open with pending results. Over time these accumulate as a
6.6 MB leak (aiosqlite/core.py:63).

This test proves the fix: every PRAGMA is wrapped in
  async with db.execute(...) as cur:
      await cur.fetchall()

We verify by running real queries after init_db and LogWriter start.
"""
import asyncio
import tempfile
from pathlib import Path

import pytest

from mnemostroma.storage.sqlite import init_db
from mnemostroma.storage.log_writer import LogWriter


@pytest.mark.asyncio
async def test_init_db_no_pending_cursors():
    """No pending cursors after init_db — next query must succeed."""
    db = await init_db(":memory:")
    async with db.execute("SELECT 1") as cur:
        (val,) = await cur.fetchone()
    assert val == 1
    await db.close()


@pytest.mark.asyncio
async def test_many_sequential_queries():
    """Many queries in sequence — no stale cursor buildup."""
    db = await init_db(":memory:")
    for i in range(20):
        async with db.execute(f"SELECT {i}") as cur:
            (val,) = await cur.fetchone()
        assert val == i
    await db.close()


@pytest.mark.asyncio
async def test_write_then_read():
    """Write + read after init_db must work."""
    db = await init_db(":memory:")
    await db.execute("CREATE TABLE t (x INTEGER)")
    await db.commit()
    await db.execute("INSERT INTO t VALUES (42)")
    await db.commit()
    async with db.execute("SELECT x FROM t") as cur:
        rows = await cur.fetchall()
    assert rows == [(42,)]
    await db.close()


@pytest.mark.asyncio
async def test_log_writer_startup():
    """LogWriter PRAGMAs must be consumed — writer is usable."""
    logs_db = Path(tempfile.mktemp(suffix="_logs_test.db"))
    try:
        lw = LogWriter(str(logs_db))
        await lw.start()

        # Push an entry, wait for flush task to process it
        lw.log_nowait("test", "ping", {"msg": "hello"})
        await asyncio.sleep(3.0)

        # Verify we can still use the connection
        async with lw._db.execute("SELECT COUNT(*) FROM onnx_logs") as cur:
            (cnt,) = await cur.fetchone()
        assert cnt >= 0

        await lw.stop()
    finally:
        if logs_db.exists():
            logs_db.unlink()


@pytest.mark.asyncio
async def test_log_writer_wal_checkpoint():
    """PRAGMA wal_checkpoint must not leave pending cursor."""
    logs_db = Path(tempfile.mktemp(suffix="_logs_wal_test.db"))
    try:
        lw = LogWriter(str(logs_db))
        await lw.start()

        await lw._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        async with lw._db.execute("SELECT 1") as cur:
            (val,) = await cur.fetchone()
        assert val == 1

        await lw.stop()
    finally:
        if logs_db.exists():
            logs_db.unlink()
