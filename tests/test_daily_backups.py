"""Automatic copies: one a day by the clock, two are kept, a bad copy replaces nothing."""
import asyncio
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mnemostroma.core import backup

DAY = 86400


def make_db(path: Path, sessions: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE sessions (session_id TEXT)")
        db.executemany("INSERT INTO sessions VALUES (?)", [(str(i),) for i in range(sessions)])
        db.commit()
    return path


def copy_at(directory: Path, age: float, sessions: int = 100) -> Path:
    name = datetime.fromtimestamp(time.time() - age).strftime("mnemo_%Y%m%d_%H%M%S.db")
    return make_db(directory / name, sessions)


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db = make_db(tmp_path / ".mnemostroma" / "mnemostroma.db", 100)
    ctx = SimpleNamespace(
        config=SimpleNamespace(storage=SimpleNamespace(backup_interval_hours=24), logging=SimpleNamespace()),
        persistence=SimpleNamespace(flush=AsyncMock()), db=AsyncMock(), db_path=str(db))
    return backup.BackupWorker(ctx)


def names(worker) -> list[str]:
    return sorted(p.name for p in worker.directory.iterdir())


# ── When ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ages, expected", [
    ([], 0), ([DAY + 5], 0), ([10 * DAY, 3600], DAY - 3600), ([DAY - 100], 100),
    ([-5 * DAY, 2 * DAY], 0),  # a copy "from the future" does not count
    ([-5 * DAY, 3600], DAY - 3600),
])
def test_due_counts_from_the_last_copy(worker, ages, expected):
    for age in ages:
        copy_at(worker.directory, age)
    assert worker._due_in() == pytest.approx(expected, abs=2)


async def _run_loop(worker, monkeypatch, rounds):
    """The loop with a clock that moves only while it sleeps."""
    now, sleeps, real = [time.time()], [], asyncio.sleep

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
        if len(sleeps) > rounds:
            raise asyncio.CancelledError
        await real(0)

    monkeypatch.setattr(backup, "_time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(backup.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await worker._loop()
    return sleeps


async def test_restarts_do_not_postpone_the_copy(worker, monkeypatch):
    copy_at(worker.directory, 25 * 3600)
    worker._do_backup = AsyncMock()
    await _run_loop(worker, monkeypatch, 1)
    assert worker._do_backup.await_count == 1  # a minute after the start, not a day


async def test_a_fresh_copy_is_not_repeated_and_the_clock_is_checked_often(worker, monkeypatch):
    copy_at(worker.directory, DAY - 2000)
    worker._do_backup = AsyncMock()
    sleeps = await _run_loop(worker, monkeypatch, 2)
    assert worker._do_backup.await_count == 0
    assert max(sleeps) <= 900  # one long timer would stand still while the laptop sleeps


async def test_a_failed_copy_is_retried_in_an_hour(worker, monkeypatch, caplog):
    worker._do_backup = AsyncMock(side_effect=OSError("disk full"))
    assert (await _run_loop(worker, monkeypatch, 2))[1:] == [3600, 3600]
    assert "disk full" in caplog.text


# ── What is kept ──────────────────────────────────────────────────────

async def test_the_new_copy_pushes_out_the_oldest(worker):
    first, second = copy_at(worker.directory, 3 * DAY), copy_at(worker.directory, 2 * DAY)
    for suffix in ("-wal", "-shm"):
        first.with_name(first.name + suffix).touch()
    (worker.directory / "mnemo_20200101_000000.part").touch()
    foreign = [worker.directory / n for n in ("pre-reembed-20261226-111946.db", "mnemo_mine.db", "mnemo_20261399_000000.db")]
    for path in foreign:
        path.touch()
    (worker.directory / "pre-install-2026-12-26").mkdir()
    await worker._do_backup()
    left = names(worker)
    [new] = set(left) - {second.name, "pre-install-2026-12-26", *(p.name for p in foreign)}
    assert first.name not in left and second.name in left and len(left) == 6
    copy = worker.directory / new
    assert backup._count_sessions(copy) == 100
    assert stat.S_IMODE(os.stat(copy).st_mode) == 0o600
    worker.ctx.persistence.flush.assert_awaited_once()
    assert worker._due_in() == pytest.approx(DAY, abs=5)


async def test_rows_that_are_only_in_the_wal_are_copied(worker):
    with closing(sqlite3.connect(worker.ctx.db_path)) as live:
        live.execute("INSERT INTO sessions VALUES ('new')")
        live.commit()
        assert Path(worker.ctx.db_path + "-wal").stat().st_size
        await worker._do_backup()
    assert backup._count_sessions(backup.list_copies(worker.directory)[0]) == 101
    [name] = names(worker)
    with closing(sqlite3.connect(worker.directory / name)) as copy:
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)  # one file, opens without -wal


@pytest.mark.parametrize("damage", ["verdict", "source"])
async def test_a_bad_copy_removes_nothing(worker, monkeypatch, damage):
    kept = [copy_at(worker.directory, n * DAY) for n in (3, 2)]
    if damage == "source":
        path = Path(worker.ctx.db_path)
        raw = bytearray(path.read_bytes())
        raw[4096:] = b"\x07" * (len(raw) - 4096)
        path.write_bytes(raw)
        path.with_name(path.name + "-wal").unlink(missing_ok=True)
    else:
        real = sqlite3.connect

        class Damaged(sqlite3.Connection):
            def execute(self, sql, *args):
                return super().execute("SELECT 'row missing'" if "integrity" in sql else sql, *args)

        monkeypatch.setattr(backup.sqlite3, "connect", lambda *a, **k: real(*a, factory=Damaged, **k))
    with pytest.raises((RuntimeError, sqlite3.Error)):
        await worker._do_backup()
    assert names(worker) == sorted(p.name for p in kept)


async def test_copies_of_an_emptied_database_do_not_push_out_the_full_one(worker, caplog):
    full = copy_at(worker.directory, 2 * DAY, sessions=1000)
    copy_at(worker.directory, DAY, sessions=3)
    await worker._do_backup()  # 100 sessions: still far fewer than there were
    assert full.name in names(worker) and len(names(worker)) == 2
    assert "is kept" in caplog.text


async def test_an_ordinary_cleanup_is_not_a_loss(worker):
    old, last = copy_at(worker.directory, 2 * DAY, sessions=190), copy_at(worker.directory, DAY, sessions=150)
    await worker._do_backup()
    assert old.name not in names(worker) and last.name in names(worker)


async def test_an_unreadable_copy_goes_first(worker):
    good = copy_at(worker.directory, 2 * DAY)
    broken = worker.directory / copy_at(worker.directory, DAY).name
    broken.write_bytes(b"not a database" * 100)
    await worker._do_backup()
    assert good.name in names(worker) and broken.name not in names(worker)


def test_once_a_day_is_the_default():
    from mnemostroma import config
    default = json.loads((Path(config.__file__).parent / "config_default.json").read_text(encoding="utf-8"))
    assert default["storage"]["backup_interval_hours"] == 24
    assert config.StorageConfig.backup_interval_hours == 24
