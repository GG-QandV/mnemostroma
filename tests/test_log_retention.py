# SPDX-License-Identifier: FSL-1.1-MIT
"""logs.db is cleaned up, gives its space back and loses no new entries meanwhile."""
import asyncio
import inspect
import logging
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mnemostroma.memory.consolidation import ConsolidationWorker
from mnemostroma.memory.dissolver import Dissolver
from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.storage import log_writer
from mnemostroma.storage.log_writer import LogWriter
from mnemostroma.tools.write import ctx_urgent

DAY_MS = 86_400_000


async def _writer(path, old, fresh):
    writer = LogWriter(str(path))
    await writer.start()
    now = int(time.time() * 1000)
    rows = [(now - 31 * DAY_MS, "c", "old", "x" * 500)] * old
    rows += [(now - 29 * DAY_MS, "c", "fresh", "{}")] * fresh
    await writer._db.executemany(
        "INSERT INTO onnx_logs (ts, component, event, data) VALUES (?, ?, ?, ?)", rows)
    await writer._db.execute(
        "INSERT INTO dissolution_log (ts) VALUES (?), (?)", (now - 31 * DAY_MS, now))
    await writer._db.commit()
    async with writer._db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cur:
        await cur.fetchall()
    return writer


async def test_cleanup_deletes_only_old_entries_and_shrinks_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(log_writer, "_CLEANUP_BATCH", 300)
    path = tmp_path / "logs.db"
    writer = await _writer(path, old=2000, fresh=7)
    before = os.path.getsize(path)

    cleaning = asyncio.create_task(writer.cleanup(retention_days=30))
    while not cleaning.done():  # writers go on during the deletion and the VACUUM
        writer.log_nowait("c", "during", {})
        await writer.snapshot_db_sizes(1.0, 1.0)
    assert await cleaning == 2001
    assert os.path.getsize(path) < before / 2
    assert await writer.cleanup(retention_days=30) == 0
    await writer.stop()

    db = sqlite3.connect(path)
    counts = dict(db.execute("SELECT event, count(*) FROM onnx_logs GROUP BY event"))
    assert counts.pop("during") > 0
    assert counts == {"fresh": 7}
    assert db.execute("SELECT count(*) FROM dissolution_log").fetchone() == (1,)
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    db.close()


async def test_cleanup_without_a_database_is_harmless(tmp_path):
    assert await LogWriter(str(tmp_path / "logs.db")).cleanup() == 0


async def test_worker_cleans_up_after_the_start_and_once_a_day(caplog):
    cleanup = AsyncMock(side_effect=RuntimeError("disk"))
    ctx = SimpleNamespace(
        config=SimpleNamespace(dissolver=SimpleNamespace(consolidation_interval_sec=0.01)),
        log_writer=SimpleNamespace(cleanup=cleanup, snapshot_db_sizes=AsyncMock()),
    )
    worker = ConsolidationWorker(ctx)
    worker.consolidate = AsyncMock()
    with caplog.at_level(logging.ERROR):
        await worker.start()
        await asyncio.sleep(0.3)
        await worker.stop()
    assert worker.consolidate.await_count > 2
    cleanup.assert_awaited_once_with(retention_days=30)  # a failure is not repeated every cycle
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


@pytest.mark.skipif("evicted_importances" not in inspect.getsource(Dissolver), reason="released builds keep no such record")
async def test_eviction_by_count_names_its_reason(monkeypatch):
    logged = []
    ctx = SimpleNamespace(
        config=SimpleNamespace(resources=SimpleNamespace(session_window_size=10, ram_hard_limit_mb=750)),
        ram_index={
            f"s{i}": SessionBrief(session_id=f"s{i}", brief="b", tags=[], importance="background",
                                  score=0.5, resolution=1.0, created_at=int(time.time()))
            for i in range(9)
        },
        persistence=SimpleNamespace(flush=AsyncMock()),
        log_writer=SimpleNamespace(log_nowait=lambda *a: logged.append(a)),
    )
    await Dissolver(ctx).check_and_evict()
    (component, _, data, _, _, level), = logged
    assert component == "dissolver.evict"
    assert (data["reason"], data["evicted_count"], level) == ("session_count", 2, "INFO")


async def test_passed_deadline_leaves_the_urgent_list():
    now = time.time()
    ctx = MagicMock(ram_index={}, dissolver=None, experience_index=None, log_writer=None, persistence=None)
    ctx.config.anchor_decay.enabled = False
    ctx.config.feedback.recalibration_enabled = False
    ctx.urgency_index = {
        "passed": {"deadline_ts": now - 1, "expired": False},
        "coming": {"deadline_ts": now + 3600, "expired": False},
    }
    await ConsolidationWorker(ctx).consolidate()
    assert [i["deadline_ts"] for i in await ctx_urgent(ctx)] == [now + 3600]
