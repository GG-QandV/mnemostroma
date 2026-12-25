# SPDX-License-Identifier: FSL-1.1-MIT
"""Test MITM proxy: no memory leaks, no orphan tasks, no stalls."""
import asyncio
import pytest
from unittest.mock import AsyncMock

from mnemostroma.integration.mnemo_mitm_proxy import (
    _parse_connect,
    _observe,
    _pipe_and_observe,
    _MAX_OBSERVE_BUF,
)


class TestParseConnect:
    def test_valid_connect(self):
        assert _parse_connect(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n") == ("api.anthropic.com", 443)

    def test_with_port_8080(self):
        assert _parse_connect(b"CONNECT example.com:8080 HTTP/1.1\r\n") == ("example.com", 8080)

    def test_invalid_no_method(self):
        assert _parse_connect(b"GET / HTTP/1.1\r\n") is None

    def test_invalid_garbage(self):
        assert _parse_connect(b"") is None


@pytest.mark.asyncio
class TestObserveNoLeaks:
    """Fire-and-forget tasks must never accumulate or stall the pipe."""

    async def test_observe_user_bypasses_pipeline(self):
        """User direction calls observe_raw, not observe — verify no dispatch to pipeline."""
        conductor = AsyncMock()
        await _observe("test.host", "request", b"hello", conductor=conductor)
        conductor.dispatch.assert_called_once_with("observe_raw", {
            "session_id": "opencode-test.host",
            "text": "hello",
            "role": "request",
        })

    async def test_observe_assistant_goes_to_pipeline(self):
        """Assistant direction calls observe with [assistant] prefix."""
        conductor = AsyncMock()
        await _observe("test.host", "response", b"response text", conductor=conductor)
        conductor.dispatch.assert_called_once_with("observe", {
            "session_id": "opencode-test.host",
            "text": "[assistant]\nresponse text",
        })

    async def test_observe_empty_data_skipped(self):
        """Empty data must not produce any IPC call."""
        conductor = AsyncMock()
        await _observe("test.host", "request", b"", conductor=conductor)
        conductor.dispatch.assert_not_called()
        await _observe("test.host", "request", b"   ", conductor=conductor)
        conductor.dispatch.assert_not_called()
        await _observe("test.host", "response", b"\n\n\n", conductor=conductor)
        conductor.dispatch.assert_not_called()

    async def test_observe_error_does_not_raise(self):
        """Dispatch failure must be swallowed, never propagate."""
        conductor = AsyncMock()
        conductor.dispatch.side_effect = RuntimeError("mock fail")
        await _observe("test.host", "request", b"data", conductor=conductor)
        await _observe("test.host", "response", b"data", conductor=conductor)

    async def test_observe_standalone_fallback(self, monkeypatch):
        """Without conductor, use safe_ipc_call."""
        calls = []
        async def fake_ipc(tool, args):
            calls.append((tool, args))
        monkeypatch.setattr("mnemostroma.integration.mnemo_mitm_proxy._ipc_call", fake_ipc)
        await _observe("h", "request", b"user text")
        await _observe("h", "response", b"assistant text")
        assert len(calls) == 2
        assert calls[0][0] == "observe_raw"
        assert calls[1][0] == "observe"


class FakePipeReader:
    """Simulates a StreamReader for _pipe_and_observe."""
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)
        self._closed = False

    async def read(self, n: int) -> bytes:
        if self._closed or not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        return chunk


class FakePipeWriter:
    def __init__(self):
        self.written = []
        self._closed = False
        self._eof = False

    def write(self, data: bytes):
        self.written.append(data)

    async def drain(self):
        pass

    def write_eof(self):
        self._eof = True

    def close(self):
        self._closed = True

    async def wait_closed(self):
        pass


@pytest.mark.asyncio
class TestPipeAndObserve:
    """Buffer logic: flush at threshold, flush remaining on close, no orphan tasks."""

    async def _drain_tasks(self):
        """Yield control so fire-and-forget _observe tasks complete."""
        await asyncio.sleep(0.05)

    async def test_small_message_buffered_then_flushed_on_close(self):
        """Data under MAX_OBSERVE_BUF stays in buffer, flushes once on connection close."""
        conductor = AsyncMock()
        src = FakePipeReader([b"small request body"])
        dst = FakePipeWriter()
        await _pipe_and_observe(src, dst, "test.host", "request", conductor=conductor)
        await self._drain_tasks()
        # Only one observe call on close
        assert conductor.dispatch.call_count == 1
        conductor.dispatch.assert_called_with("observe_raw", {
            "session_id": "opencode-test.host",
            "text": "small request body",
            "role": "request",
        })

    async def test_large_message_flushed_at_threshold(self):
        """Data exceeding _MAX_OBSERVE_BUF triggers intermediate flush."""
        conductor = AsyncMock()
        chunk = b"x" * _MAX_OBSERVE_BUF
        remainder = b"remaining"
        src = FakePipeReader([chunk, remainder])
        dst = FakePipeWriter()
        await _pipe_and_observe(src, dst, "test.host", "request", conductor=conductor)
        await self._drain_tasks()
        # Intermediate flush (100KB) + final flush on close
        assert conductor.dispatch.call_count == 2

    async def test_empty_pipe_no_observe(self):
        """No data → no observe calls."""
        conductor = AsyncMock()
        src = FakePipeReader([])
        dst = FakePipeWriter()
        await _pipe_and_observe(src, dst, "test.host", "request", conductor=conductor)
        await self._drain_tasks()
        conductor.dispatch.assert_not_called()

    async def test_pipe_error_does_not_leak(self):
        """Connection errors must not raise, observe still called for buffered data."""
        class BrokenReader:
            async def read(self, n):
                raise ConnectionResetError("mock reset")

        conductor = AsyncMock()
        src = BrokenReader()
        dst = FakePipeWriter()
        await _pipe_and_observe(src, dst, "test.host", "response", conductor=conductor)
        await self._drain_tasks()
        conductor.dispatch.assert_not_called()

    async def test_no_orphan_tasks_after_pipe(self):
        """All asyncio.create_task(...) must complete or settle after pipe ends."""
        conductor = AsyncMock()
        src = FakePipeReader([b"part1", b"part2"])
        dst = FakePipeWriter()
        await _pipe_and_observe(src, dst, "test.host", "response", conductor=conductor)
        await asyncio.sleep(0.1)
        loop = asyncio.get_running_loop()
        pending = [t for t in asyncio.all_tasks(loop) if not t.done() and "test_mitm" not in str(t)]
        assert len(pending) == 0, f"Orphan tasks remain: {pending}"

    async def test_concurrent_pipes_no_task_leak(self):
        """Multiple concurrent pipes must not accumulate tasks."""
        conductor = AsyncMock()
        pipes = []
        for i in range(10):
            src = FakePipeReader([b"data"])
            dst = FakePipeWriter()
            pipes.append(_pipe_and_observe(src, dst, "h", "response", conductor=conductor))
        await asyncio.gather(*pipes)
        await asyncio.sleep(0.1)
        loop = asyncio.get_running_loop()
        pending = [t for t in asyncio.all_tasks(loop) if not t.done() and "test_mitm" not in str(t)]
        assert len(pending) == 0, f"Orphan tasks after 10 concurrent pipes: {pending}"


@pytest.mark.asyncio
class TestObserveRawDispatch:
    """Verify conductor.dispatch("observe_raw", ...) queues RawObservation without pipeline."""

    async def test_observe_raw_queues_observation(self):
        """observe_raw must queue RawObservation via db_manager, not write directly."""
        from mnemostroma.conductor import Conductor
        from mnemostroma.memory.session_index import RawObservation
        from unittest.mock import MagicMock

        conductor = Conductor()
        conductor.ctx = AsyncMock()
        conductor.ctx.persistence = AsyncMock()

        # Mock db_manager to capture queue_write calls
        mock_db_manager = MagicMock()
        conductor.db_manager = mock_db_manager

        result = await conductor.dispatch("observe_raw", {
            "session_id": "opencode-test",
            "text": "user prompt",
            "role": "request",
        })
        assert result == {"ok": True, "mode": "raw"}

        # Verify queue_write was called with RawObservation
        mock_db_manager.queue_write.assert_called_once()
        obs = mock_db_manager.queue_write.call_args[0][0]
        assert isinstance(obs, RawObservation)
        assert obs.session_id == "opencode-test"
        assert obs.text == "user prompt"
        assert obs.role == "request"

    async def test_observe_raw_no_db_manager_returns_ok(self):
        """observe_raw must still return ok even if db_manager is None."""
        from mnemostroma.conductor import Conductor

        conductor = Conductor()
        conductor.ctx = AsyncMock()
        conductor.ctx.persistence = AsyncMock()
        conductor.db_manager = None

        result = await conductor.dispatch("observe_raw", {
            "session_id": "opencode-test",
            "text": "user prompt",
            "role": "request",
        })
        assert result == {"ok": True, "mode": "raw"}

    async def test_observe_raw_does_not_touch_ctx_db(self):
        """observe_raw must not call ctx.db.execute — that blocks the event loop."""
        from mnemostroma.conductor import Conductor
        from unittest.mock import MagicMock

        conductor = Conductor()
        conductor.ctx = AsyncMock()
        conductor.ctx.persistence = AsyncMock()
        mock_db_manager = MagicMock()
        conductor.db_manager = mock_db_manager

        await conductor.dispatch("observe_raw", {
            "session_id": "test",
            "text": "data",
            "role": "user",
        })

        # ctx.db.execute must NOT be called
        conductor.ctx.db.execute.assert_not_called()
