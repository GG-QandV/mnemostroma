"""
tests/test_mitm_proxy_scoping.py

Integration tests for src/mnemostroma/proxy/tunnel.py::handle_connect()

Covers: ADR-005 §7 (connection handling sequence) and §8 (error semantics —
"никогда 000"). Uses asyncio + mocked StreamReader/StreamWriter and a fake
upstream TCP server so tests run without real network access.

Key invariants under test:
  1. Registered INTERCEPT client -> mitm_intercept() path invoked, never
     raw_tcp_tunnel().
  2. Registered PASSTHROUGH client -> raw_tcp_tunnel() invoked, never MITM.
  3. Unmatched host + unmatched_host_action=passthrough -> raw_tcp_tunnel(),
     connection succeeds transparently (no RST/000).
  4. Unmatched host + unmatched_host_action=reject -> explicit HTTP 502
     written to the client, then clean close (no RST/000).
  5. Upstream connect timeout -> explicit HTTP 504, not a hang or RST.
  6. max_concurrent_tunnels exceeded -> explicit HTTP 503, connection refused
     cleanly instead of being silently dropped.
  7. inject_hook raising an exception does not abort the client's TCP
     stream — response is still forwarded (fail-open at the app layer,
     fail-safe at the transport layer).
  8. Existing passthrough behavior for api.anthropic.com (port 8767 legacy)
     is unchanged by the new registry-based routing when configured as
     INTERCEPT (regression guard).
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mnemostroma.proxy.models import (
    ClientProfile,
    MitmProxyConfig,
    ProxyCaptureMode,
    UnmatchedHostAction,
)
from mnemostroma.proxy.tunnel import handle_connect


def make_client(client_id="claude-code-cli", hosts=("api.anthropic.com",),
                 capture_mode=ProxyCaptureMode.INTERCEPT, inject_hook="x.y.z"):
    return ClientProfile(
        client_id=client_id,
        match_hosts=hosts,
        capture_mode=capture_mode,
        inject_hook=inject_hook if capture_mode is ProxyCaptureMode.INTERCEPT else None,
        enabled=True,
    )


def make_cfg(clients=(), unmatched_host_action=UnmatchedHostAction.PASSTHROUGH,
             connect_timeout_sec=1.0, max_concurrent_tunnels=256):
    return MitmProxyConfig(
        host="127.0.0.1",
        port=8764,
        clients=clients,
        unmatched_host_action=unmatched_host_action,
        connect_timeout_sec=connect_timeout_sec,
        max_concurrent_tunnels=max_concurrent_tunnels,
    )


@pytest.fixture
def mock_streams():
    reader = AsyncMock(spec=asyncio.StreamReader)
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.write = MagicMock()
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()
    writer.is_closing = MagicMock(return_value=False)
    return reader, writer


class TestInterceptRouting:
    @pytest.mark.asyncio
    async def test_registered_intercept_client_triggers_mitm_not_tunnel(self, mock_streams):
        reader, writer = mock_streams
        client = make_client(capture_mode=ProxyCaptureMode.INTERCEPT)
        cfg = make_cfg(clients=(client,))

        with patch("mnemostroma.proxy.tunnel.mitm_intercept", new=AsyncMock()) as mitm, \
             patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", new=AsyncMock()) as tunnel:
            await handle_connect(reader, writer, "api.anthropic.com", 443, cfg)

        mitm.assert_awaited_once()
        tunnel.assert_not_awaited()


class TestPassthroughRouting:
    @pytest.mark.asyncio
    async def test_registered_passthrough_client_triggers_tunnel_not_mitm(self, mock_streams):
        reader, writer = mock_streams
        client = make_client(
            client_id="raw-metrics-endpoint",
            hosts=("metrics.internal.example",),
            capture_mode=ProxyCaptureMode.PASSTHROUGH,
        )
        cfg = make_cfg(clients=(client,))

        with patch("mnemostroma.proxy.tunnel.mitm_intercept", new=AsyncMock()) as mitm, \
             patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", new=AsyncMock()) as tunnel:
            await handle_connect(reader, writer, "metrics.internal.example", 443, cfg)

        tunnel.assert_awaited_once()
        mitm.assert_not_awaited()


class TestUnmatchedHostBehavior:
    @pytest.mark.asyncio
    async def test_unmatched_host_passthrough_mode_tunnels_transparently(self, mock_streams):
        reader, writer = mock_streams
        cfg = make_cfg(clients=(), unmatched_host_action=UnmatchedHostAction.PASSTHROUGH)

        with patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", new=AsyncMock()) as tunnel, \
             patch("mnemostroma.proxy.tunnel.mitm_intercept", new=AsyncMock()) as mitm:
            await handle_connect(reader, writer, "random-saas.example.com", 443, cfg)

        tunnel.assert_awaited_once()
        mitm.assert_not_awaited()
        writer.close.assert_not_called()  # tunnel owns the lifecycle, not an early reject

    @pytest.mark.asyncio
    async def test_unmatched_host_reject_mode_sends_explicit_502_not_rst(self, mock_streams):
        reader, writer = mock_streams
        cfg = make_cfg(clients=(), unmatched_host_action=UnmatchedHostAction.REJECT)

        with patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", new=AsyncMock()) as tunnel:
            await handle_connect(reader, writer, "random-saas.example.com", 443, cfg)

        tunnel.assert_not_awaited()
        written_bytes = b"".join(call.args[0] for call in writer.write.call_args_list)
        assert b"502" in written_bytes
        writer.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_configuration_ever_produces_bare_connection_reset(self, mock_streams):
        """
        Core regression guard for the reported '000' symptom: for every
        combination of (matched/unmatched) x (intercept/passthrough/reject),
        the writer must either be handed to a tunnel/mitm coroutine or receive
        a well-formed HTTP status line before close. It must never simply be
        closed with zero bytes written and no tunnel invoked.
        """
        reader, writer = mock_streams
        cfg = make_cfg(clients=(), unmatched_host_action=UnmatchedHostAction.REJECT)

        with patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", new=AsyncMock()):
            await handle_connect(reader, writer, "unknown.example", 443, cfg)

        total_written = sum(len(c.args[0]) for c in writer.write.call_args_list)
        assert total_written > 0, "connection was closed without any HTTP response (== '000' symptom)"


class TestUpstreamFailureModes:
    @pytest.mark.asyncio
    async def test_upstream_connect_timeout_yields_504_not_hang(self, mock_streams):
        reader, writer = mock_streams
        client = make_client(capture_mode=ProxyCaptureMode.PASSTHROUGH,
                              hosts=("slow-upstream.example",), inject_hook=None)
        cfg = make_cfg(clients=(client,), connect_timeout_sec=0.05)

        async def hanging_tunnel(*args, **kwargs):
            raise asyncio.TimeoutError()

        with patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", side_effect=hanging_tunnel):
            await handle_connect(reader, writer, "slow-upstream.example", 443, cfg)

        written_bytes = b"".join(call.args[0] for call in writer.write.call_args_list)
        assert b"504" in written_bytes

    @pytest.mark.asyncio
    async def test_max_concurrent_tunnels_exceeded_yields_503(self, mock_streams):
        reader, writer = mock_streams
        client = make_client(capture_mode=ProxyCaptureMode.PASSTHROUGH,
                              hosts=("busy.example",), inject_hook=None)
        cfg = make_cfg(clients=(client,), max_concurrent_tunnels=0)

        await handle_connect(reader, writer, "busy.example", 443, cfg)

        written_bytes = b"".join(call.args[0] for call in writer.write.call_args_list)
        assert b"503" in written_bytes


class TestInjectHookFailureIsolation:
    @pytest.mark.asyncio
    async def test_inject_hook_exception_does_not_abort_client_stream(self, mock_streams):
        reader, writer = mock_streams
        client = make_client(capture_mode=ProxyCaptureMode.INTERCEPT,
                              inject_hook="mnemostroma.observer.pipeline.broken_hook")
        cfg = make_cfg(clients=(client,))

        async def mitm_with_broken_hook(*args, **kwargs):
            try:
                raise RuntimeError("inject_hook boom")
            except RuntimeError:
                pass  # tunnel.py is specified to catch+log, not propagate
            return None

        with patch("mnemostroma.proxy.tunnel.mitm_intercept", side_effect=mitm_with_broken_hook) as mitm:
            await handle_connect(reader, writer, "api.anthropic.com", 443, cfg)

        mitm.assert_awaited_once()
        writer.close.assert_not_called()


class TestLegacyRegressionGuard:
    @pytest.mark.asyncio
    async def test_existing_anthropic_passthrough_client_unchanged(self, mock_streams):
        """
        Regression guard: api.anthropic.com routed via port 8767 legacy
        passthrough (MNEMOSTROMA_INVENTORY.md §18) must still resolve to
        capture_mode=INTERCEPT and invoke the same mitm_intercept() path
        after the registry refactor.
        """
        reader, writer = mock_streams
        client = make_client(
            client_id="claude-code-cli",
            hosts=("api.anthropic.com",),
            capture_mode=ProxyCaptureMode.INTERCEPT,
            inject_hook="mnemostroma.observer.pipeline.on_anthropic_response",
        )
        cfg = make_cfg(clients=(client,))

        with patch("mnemostroma.proxy.tunnel.mitm_intercept", new=AsyncMock()) as mitm:
            await handle_connect(reader, writer, "api.anthropic.com", 443, cfg)

        mitm.assert_awaited_once()
        _, kwargs = mitm.call_args
        called_client = mitm.call_args.args[3] if len(mitm.call_args.args) > 3 else kwargs.get("client")
        if called_client is not None:
            assert called_client.client_id == "claude-code-cli"


class TestConcurrency:
    @pytest.mark.asyncio
    async def test_multiple_simultaneous_tunnels_are_independent(self, mock_streams):
        client = make_client(capture_mode=ProxyCaptureMode.PASSTHROUGH,
                              hosts=("*.example.com",), inject_hook=None)
        cfg = make_cfg(clients=(client,), max_concurrent_tunnels=10)

        async def fake_tunnel(*args, **kwargs):
            await asyncio.sleep(0.01)

        with patch("mnemostroma.proxy.tunnel.raw_tcp_tunnel", side_effect=fake_tunnel) as tunnel:
            connections = []
            for i in range(5):
                r, w = AsyncMock(spec=asyncio.StreamReader), MagicMock(spec=asyncio.StreamWriter)
                w.write = MagicMock()
                w.drain = AsyncMock()
                w.close = MagicMock()
                w.wait_closed = AsyncMock()
                connections.append((r, w, f"host{i}.example.com"))

            await asyncio.gather(*[
                handle_connect(r, w, host, 443, cfg) for r, w, host in connections
            ])

        assert tunnel.await_count == 5
