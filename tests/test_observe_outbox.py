# SPDX-License-Identifier: FSL-1.1-MIT
"""The observe queue: nothing is lost on the way and nothing is called done too early."""
import asyncio
import time
from types import SimpleNamespace

import pytest

import mnemostroma.conductor as conductor_module
from mnemostroma.conductor import Conductor
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.storage.sqlite import DatabaseManager, init_db


@pytest.fixture
async def outbox(tmp_path):
    db = await init_db(tmp_path / "t.db")
    layer = PersistenceLayer(DatabaseManager(db, config=SimpleNamespace(storage=None, db=None)))
    await layer._ensure_outbox()
    yield layer
    await db.close()


async def _drain(monkeypatch, layer, observer, until, limit=5.0):
    """Run the real worker with ``observer`` in place of the pipeline."""
    async def pipeline(text, session_id, ctx, **fields):
        return await observer(session_id, fields)

    monkeypatch.setattr("mnemostroma.observer.pipeline.observer_pipeline", pipeline)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(conductor_module.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))
    conductor = Conductor()
    conductor.ctx = SimpleNamespace(persistence=layer, current_intent_vector=None)
    worker = asyncio.create_task(conductor._outbox_worker())
    deadline = time.monotonic() + limit
    while not await until() and time.monotonic() < deadline:
        await real_sleep(0.01)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


async def _status(layer):
    rows = await layer._db.db.execute_fetchall("SELECT session_id, status FROM observe_outbox")
    return dict(rows)


async def test_role_and_time_survive_the_queue(outbox, monkeypatch):
    seen = {}
    two_hours_ago = time.time() - 7200

    async def observer(session_id, fields):
        seen[session_id] = fields

    conductor = Conductor()
    conductor.ctx = SimpleNamespace(persistence=outbox)
    await conductor.dispatch("outbox_put", {
        "session_id": "a", "text": "hello there", "role": "assistant",
        "observed_at": two_hours_ago, "project_id": "p",
    })
    await outbox.outbox_put("b", "no time given")

    async def both():
        return len(seen) == 2
    await _drain(monkeypatch, outbox, observer, both)

    assert seen["a"]["role"] == "assistant" and seen["a"]["project_id"] == "p"
    assert seen["a"]["observed_at"] == pytest.approx(two_hours_ago)
    assert seen["b"]["observed_at"] == pytest.approx(time.time(), abs=5)  # when it was queued


@pytest.mark.parametrize("fault", ["raises", "hangs"])
async def test_a_failed_exchange_is_repeated_and_does_not_block_others(outbox, monkeypatch, fault):
    monkeypatch.setattr(conductor_module, "_OBSERVE_TIMEOUT", 0.05, raising=False)
    calls = []

    async def observer(session_id, fields):
        calls.append(session_id)
        if session_id == "bad" and calls.count("bad") == 1:
            if fault == "raises":
                raise RuntimeError("observer failed")
            await asyncio.Event().wait()

    await outbox.outbox_put("bad", "first text")
    await outbox.outbox_put("good", "second text")

    async def finished():
        return set((await _status(outbox)).values()) == {"done"}
    await _drain(monkeypatch, outbox, observer, finished)

    assert calls.count("bad") == 2 and calls.count("good") == 1


async def test_not_done_until_it_is_on_disk(outbox, monkeypatch):
    async def observer(session_id, fields):
        pass

    async def disk_full():
        raise OSError("disk full")
    monkeypatch.setattr(outbox, "flush", disk_full)
    await outbox.outbox_put("a", "some text")

    async def given_up():
        return (await _status(outbox))["a"] != "pending"
    await _drain(monkeypatch, outbox, observer, given_up)

    assert await _status(outbox) == {"a": "failed"}


async def test_a_queue_from_an_older_version_is_upgraded(tmp_path):
    db = await init_db(tmp_path / "old.db")
    await db.execute("DROP TABLE IF EXISTS observe_outbox")
    await db.execute(
        "CREATE TABLE observe_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, "
        "text TEXT NOT NULL, created_at INTEGER NOT NULL DEFAULT (unixepoch()), "
        "status TEXT NOT NULL DEFAULT 'pending', retry INTEGER NOT NULL DEFAULT 0)"
    )
    await db.execute("INSERT INTO observe_outbox (session_id, text, created_at) VALUES ('old', 'x', 1000)")
    layer = PersistenceLayer(DatabaseManager(db, config=SimpleNamespace(storage=None, db=None)))
    await layer._ensure_outbox()
    await layer._ensure_outbox()

    (row,) = await layer.outbox_pending()
    assert (row["session_id"], row["role"], row["observed_at"]) == ("old", None, 1000)
    await db.close()
