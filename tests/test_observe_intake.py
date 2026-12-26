"""Capture time, repeated deliveries and the version reported to the extension."""
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

import mnemostroma
from mnemostroma.integration.mcp_sse_adapter import make_observe_app
from mnemostroma.integration.observe_intake import ObserveIntake
from mnemostroma.observer.steps.score_step import _capture_time
from mnemostroma.tool_args import ToolArgumentError, validate_tool_args

STAMP = "2026-12-26T10:00:00.500Z"
EPOCH = datetime(2026, 12, 26, 10, 0, 0, 500_000, tzinfo=UTC).timestamp()
BODY = {"session_id": "s", "text": "t", "exchangeId": "s-1", "timestamp": STAMP}


async def test_passes_the_capture_time_once_per_exchange():
    intake, observe = ObserveIntake(), AsyncMock()
    assert await intake.receive(BODY, observe)
    assert await intake.receive(dict(BODY), observe)
    observe.assert_awaited_once_with({"session_id": "s", "text": "t", "observed_at": EPOCH})
    assert await intake.receive({**BODY, "exchangeId": "s-2"}, observe)
    assert observe.await_count == 2


async def test_a_failed_exchange_can_be_sent_again():
    intake, observe = ObserveIntake(), AsyncMock(side_effect=[RuntimeError("busy"), None])
    with pytest.raises(RuntimeError):
        await intake.receive(BODY, observe)
    assert await intake.receive(BODY, observe)
    assert observe.await_count == 2


async def test_bodies_without_an_exchange_id_are_never_repeats():
    intake, observe = ObserveIntake(), AsyncMock()
    for _ in range(2):
        assert await intake.receive({"session_id": "s", "text": "t"}, observe)
    assert observe.await_count == 2


@pytest.mark.parametrize("stamp", ["", "yesterday", 5, None, ["x"]])
async def test_an_unreadable_time_is_left_out(stamp):
    observe = AsyncMock()
    assert await ObserveIntake().receive({**BODY, "timestamp": stamp}, observe)
    assert "observed_at" not in observe.await_args.args[0]


async def test_memory_of_exchanges_is_bounded(monkeypatch):
    monkeypatch.setattr("mnemostroma.integration.observe_intake._REMEMBERED", 2)
    intake, observe = ObserveIntake(), AsyncMock()
    for n in (1, 2, 3, 1):
        await intake.receive({**BODY, "exchangeId": f"s-{n}"}, observe)
    assert observe.await_count == 4
    assert len(intake._seen) == 2


def test_capture_time_is_used_only_when_possible():
    now = time.time()
    assert _capture_time(now - 3600) == int(now - 3600)
    for wrong in (None, now + 3600, 0, now - 400 * 86400):
        assert abs(_capture_time(wrong) - now) <= 1


@pytest.mark.parametrize("value", ["1", True, [1]])
def test_observed_at_must_be_a_number(value):
    with pytest.raises(ToolArgumentError):
        validate_tool_args("observe", {"session_id": "s", "text": "t", "observed_at": value})
    validate_tool_args("observe", {"session_id": "s", "text": "t", "observed_at": 1.5})


def test_health_names_the_packaged_extension():
    manifest = Path(mnemostroma.__file__).parent / "extension" / "manifest.json"
    app = make_observe_app(conductor=AsyncMock())
    with TestClient(app, base_url="http://127.0.0.1:8766", client=("127.0.0.1", 50000)) as client:
        body = client.get("/health").json()
    assert body["extension_version"] == json.loads(manifest.read_text())["version"]
