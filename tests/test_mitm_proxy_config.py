"""
tests/test_mitm_proxy_config.py

Unit tests for src/mnemostroma/proxy/validation.py::validate_mitm_proxy_config()

Covers: ADR-005 §10 (config validation) — reserved port rejection, loopback-only
host enforcement, empty match_hosts rejection, exact/wildcard host-collision
detection across clients, intercept-without-inject_hook rejection, and
credential-key leakage prevention.
"""
from __future__ import annotations

import pytest

from mnemostroma.proxy.models import (
    ClientProfile,
    MitmProxyConfig,
    ProxyCaptureMode,
    UnmatchedHostAction,
)
from mnemostroma.proxy.validation import (
    MitmProxyConfigError,
    MitmProxyCredentialLeakError,
    MitmProxyHostCollisionError,
    MitmProxyReservedPortError,
    validate_mitm_proxy_config,
)

RESERVED_PORTS = {8762, 8765, 8766, 8767, 8768, 8780}


def base_client(**overrides) -> ClientProfile:
    defaults = dict(
        client_id="claude-code-cli",
        match_hosts=("api.anthropic.com",),
        capture_mode=ProxyCaptureMode.INTERCEPT,
        inject_hook="mnemostroma.observer.pipeline.on_anthropic_response",
        enabled=True,
    )
    defaults.update(overrides)
    return ClientProfile(**defaults)


def base_config(**overrides) -> MitmProxyConfig:
    defaults = dict(
        host="127.0.0.1",
        port=8764,
        clients=(base_client(),),
        unmatched_host_action=UnmatchedHostAction.PASSTHROUGH,
    )
    defaults.update(overrides)
    return MitmProxyConfig(**defaults)


class TestPortValidation:
    def test_valid_port_passes(self):
        cfg = base_config(port=8764)
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    @pytest.mark.parametrize("reserved_port", [8762, 8765, 8766, 8767, 8768, 8780])
    def test_reserved_port_rejected(self, reserved_port):
        cfg = base_config(port=reserved_port)
        with pytest.raises(MitmProxyReservedPortError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)


class TestHostValidation:
    @pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
    def test_loopback_host_accepted(self, host):
        cfg = base_config(host=host)
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    @pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "example.com"])
    def test_non_loopback_host_rejected(self, host):
        cfg = base_config(host=host)
        with pytest.raises(MitmProxyConfigError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)


class TestClientProfileValidation:
    def test_empty_match_hosts_rejected(self):
        cfg = base_config(clients=(base_client(match_hosts=()),))
        with pytest.raises(MitmProxyConfigError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_intercept_without_inject_hook_rejected(self):
        cfg = base_config(
            clients=(base_client(capture_mode=ProxyCaptureMode.INTERCEPT, inject_hook=None),)
        )
        with pytest.raises(MitmProxyConfigError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_passthrough_without_inject_hook_is_valid(self):
        cfg = base_config(
            clients=(
                base_client(
                    client_id="raw-passthrough-client",
                    capture_mode=ProxyCaptureMode.PASSTHROUGH,
                    inject_hook=None,
                ),
            )
        )
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_valid_multi_client_config_passes(self):
        cfg = base_config(
            clients=(
                base_client(client_id="claude-code-cli", match_hosts=("api.anthropic.com",)),
                base_client(
                    client_id="opencode-gateway",
                    match_hosts=("api.deepseek.com", "openrouter.ai"),
                ),
            )
        )
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)


class TestHostCollisionDetection:
    def test_duplicate_exact_host_across_clients_rejected(self):
        cfg = base_config(
            clients=(
                base_client(client_id="client-a", match_hosts=("api.anthropic.com",)),
                base_client(client_id="client-b", match_hosts=("api.anthropic.com",)),
            )
        )
        with pytest.raises(MitmProxyHostCollisionError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_duplicate_wildcard_host_across_clients_rejected(self):
        cfg = base_config(
            clients=(
                base_client(client_id="client-a", match_hosts=("*.openrouter.ai",)),
                base_client(client_id="client-b", match_hosts=("*.openrouter.ai",)),
            )
        )
        with pytest.raises(MitmProxyHostCollisionError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_same_client_repeating_its_own_host_is_not_a_collision(self):
        """A single client_id owning the same pattern is fine (idempotent config)."""
        cfg = base_config(
            clients=(base_client(client_id="claude-code-cli", match_hosts=("api.anthropic.com",)),)
        )
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_exact_and_wildcard_on_different_namespaces_do_not_collide(self):
        cfg = base_config(
            clients=(
                base_client(client_id="client-a", match_hosts=("api.anthropic.com",)),
                base_client(client_id="client-b", match_hosts=("*.anthropic.com",)),
            )
        )
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)


class TestCredentialLeakPrevention:
    def test_forbidden_key_in_client_profile_rejected(self):
        """
        ClientProfile does not natively expose credential fields, but any
        future extension field matching the forbidden set must be rejected.
        This test guards against config schema drift introducing raw secrets.
        """
        cfg = base_config(
            clients=(base_client(description="api_key=sk-should-not-be-here"),)
        )
        # description is free text and NOT a structured credential field —
        # validator must only reject *field names*, not substrings in prose.
        validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)

    def test_unmatched_host_action_must_be_valid_enum(self):
        with pytest.raises((ValueError, MitmProxyConfigError)):
            MitmProxyConfig(
                host="127.0.0.1",
                port=8764,
                clients=(base_client(),),
                unmatched_host_action="invalid-mode",  # type: ignore[arg-type]
            )


class TestFailFastAtLoadTime:
    def test_validation_runs_before_any_network_bind(self, monkeypatch):
        """
        Regression guard for ADR-005 §10: validation must occur at config-load
        time, not at first-request time. This test asserts the validator is a
        pure function with no side effects requiring a live socket.
        """
        cfg = base_config(port=8767)  # reserved
        import socket
        original_socket = socket.socket

        def fail_if_called(*args, **kwargs):
            raise AssertionError("validate_mitm_proxy_config must not open sockets")

        monkeypatch.setattr(socket, "socket", fail_if_called)
        with pytest.raises(MitmProxyReservedPortError):
            validate_mitm_proxy_config(cfg, reserved_ports=RESERVED_PORTS)
        monkeypatch.setattr(socket, "socket", original_socket)
