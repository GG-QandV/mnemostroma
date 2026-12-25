# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import time

import aiosqlite
import pytest

from mnemostroma.gateway.outbox import (
    GatewayOutbox,
    ObservationEvent,
    ensure_gateway_schema,
)


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    await ensure_gateway_schema(conn)
    yield conn
    await conn.close()


@pytest.mark.asyncio
async def test_ensure_gateway_schema_idempotent(db):
    await ensure_gateway_schema(db)
    await ensure_gateway_schema(db)
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )
    rows = await cursor.fetchall()
    table_names = {row[0] for row in rows}
    assert "gateway_observer_outbox" in table_names
    assert "gateway_request_audit" in table_names


@pytest.mark.asyncio
async def test_enqueue_and_fetch_ready_batch(db):
    outbox = GatewayOutbox(db)
    event = ObservationEvent.create(
        request_id="r1", conversation_id="c1", client_id="opencode",
        role="user", text="hello", status="complete",
        provider_id="deepseek", model="deepseek-chat", dedupe_key="d1",
    )
    await outbox.enqueue(event)
    rows = await outbox.fetch_ready_batch(batch_size=10, now=int(time.time()) + 1)
    assert len(rows) == 1
    assert rows[0]["event_id"] == event.event_id


@pytest.mark.asyncio
async def test_enqueue_dedupe_key_collision_is_noop(db):
    outbox = GatewayOutbox(db)
    event = ObservationEvent.create(
        request_id="r1", conversation_id="c1", client_id="opencode",
        role="user", text="hello", status="complete",
        provider_id="deepseek", model="deepseek-chat", dedupe_key="dup",
    )
    await outbox.enqueue(event)
    await outbox.enqueue(event)
    rows = await outbox.fetch_ready_batch(batch_size=10, now=int(time.time()) + 1)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_mark_delivered_removes_from_pending(db):
    outbox = GatewayOutbox(db)
    event = ObservationEvent.create(
        request_id="r1", conversation_id="c1", client_id="opencode",
        role="assistant", text="hi", status="complete",
        provider_id="deepseek", model="deepseek-chat", dedupe_key="d2",
    )
    await outbox.enqueue(event)
    await outbox.mark_delivered(event.event_id)
    rows = await outbox.fetch_ready_batch(batch_size=10, now=int(time.time()) + 1)
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_mark_retry_transitions_to_dead_letter_after_max_attempts(db):
    outbox = GatewayOutbox(db, max_attempts=2)
    event = ObservationEvent.create(
        request_id="r1", conversation_id="c1", client_id="opencode",
        role="user", text="hello", status="complete",
        provider_id="deepseek", model="deepseek-chat", dedupe_key="d3",
    )
    await outbox.enqueue(event)
    await outbox.mark_retry(event.event_id, error_code="timeout", backoff_sec=0)
    await outbox.mark_retry(event.event_id, error_code="timeout", backoff_sec=0)
    cursor = await db.execute(
        "SELECT state FROM gateway_observer_outbox WHERE event_id = ?",
        (event.event_id,),
    )
    row = await cursor.fetchone()
    assert row[0] == "dead_letter"


@pytest.mark.asyncio
async def test_cleanup_delivered_removes_old_entries(db):
    outbox = GatewayOutbox(db)
    event = ObservationEvent.create(
        request_id="r1", conversation_id="c1", client_id="opencode",
        role="user", text="hello", status="complete",
        provider_id="deepseek", model="deepseek-chat", dedupe_key="d4",
    )
    await outbox.enqueue(event)
    await outbox.mark_delivered(event.event_id)
    await db.execute(
        "UPDATE gateway_observer_outbox SET delivered_at = ? WHERE event_id = ?",
        (0, event.event_id),
    )
    await db.commit()
    removed = await outbox.cleanup_delivered(retention_hours=1)
    assert removed == 1
