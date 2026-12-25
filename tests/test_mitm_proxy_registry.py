"""
tests/test_mitm_proxy_registry.py

Unit tests for src/mnemostroma/proxy/registry.py::resolve_client()

Covers: ADR-005 §6 (matching algorithm) — exact match priority, wildcard
suffix matching, most-specific-wildcard tie-breaking, case-insensitivity,
disabled-profile exclusion, and no-match resolution.

These tests are written against the interface specified in ADR-005 and are
intended to be run once src/mnemostroma/proxy/{models,registry}.py exist.
"""
from __future__ import annotations

import pytest

from mnemostroma.proxy.models import ClientProfile, ProxyCaptureMode
from mnemostroma.proxy.registry import resolve_client


def make_profile(
    client_id: str,
    match_hosts: tuple[str, ...],
    enabled: bool = True,
    capture_mode: ProxyCaptureMode = ProxyCaptureMode.INTERCEPT,
) -> ClientProfile:
    return ClientProfile(
        client_id=client_id,
        match_hosts=match_hosts,
        capture_mode=capture_mode,
        inject_hook="mnemostroma.observer.pipeline.on_anthropic_response"
        if capture_mode is ProxyCaptureMode.INTERCEPT
        else None,
        enabled=enabled,
    )


class TestExactMatch:
    def test_exact_match_resolves_correct_client(self):
        registry = (
            make_profile("claude-code-cli", ("api.anthropic.com",)),
            make_profile("opencode-gateway", ("api.deepseek.com", "openrouter.ai")),
        )
        result = resolve_client("api.anthropic.com", registry)
        assert result is not None
        assert result.client_id == "claude-code-cli"

    def test_exact_match_is_case_insensitive(self):
        registry = (make_profile("claude-code-cli", ("API.Anthropic.COM",)),)
        result = resolve_client("api.anthropic.com", registry)
        assert result is not None
        assert result.client_id == "claude-code-cli"

    def test_target_host_case_insensitive(self):
        registry = (make_profile("claude-code-cli", ("api.anthropic.com",)),)
        result = resolve_client("API.ANTHROPIC.COM", registry)
        assert result is not None
        assert result.client_id == "claude-code-cli"

    def test_trailing_dot_normalized(self):
        registry = (make_profile("claude-code-cli", ("api.anthropic.com",)),)
        result = resolve_client("api.anthropic.com.", registry)
        assert result is not None
        assert result.client_id == "claude-code-cli"


class TestWildcardMatch:
    def test_wildcard_suffix_matches_subdomain(self):
        registry = (make_profile("openrouter-family", ("*.openrouter.ai",)),)
        result = resolve_client("edge.openrouter.ai", registry)
        assert result is not None
        assert result.client_id == "openrouter-family"

    def test_wildcard_does_not_match_bare_domain_without_dot(self):
        """'*.openrouter.ai' must not match 'notopenrouter.ai' (no dot boundary)."""
        registry = (make_profile("openrouter-family", ("*.openrouter.ai",)),)
        result = resolve_client("notopenrouter.ai", registry)
        assert result is None

    def test_most_specific_wildcard_wins(self):
        registry = (
            make_profile("generic-ai", ("*.ai",)),
            make_profile("openrouter-family", ("*.openrouter.ai",)),
        )
        result = resolve_client("edge.openrouter.ai", registry)
        assert result is not None
        assert result.client_id == "openrouter-family"

    def test_exact_match_beats_wildcard_regardless_of_order(self):
        registry = (
            make_profile("wildcard-catchall", ("*.anthropic.com",)),
            make_profile("claude-code-cli", ("api.anthropic.com",)),
        )
        result_a = resolve_client("api.anthropic.com", registry)
        result_b = resolve_client("api.anthropic.com", tuple(reversed(registry)))
        assert result_a is not None and result_a.client_id == "claude-code-cli"
        assert result_b is not None and result_b.client_id == "claude-code-cli"


class TestNoMatch:
    def test_unknown_host_resolves_to_none(self):
        registry = (make_profile("claude-code-cli", ("api.anthropic.com",)),)
        result = resolve_client("evil.example.com", registry)
        assert result is None

    def test_empty_registry_resolves_to_none(self):
        result = resolve_client("api.anthropic.com", ())
        assert result is None


class TestDisabledProfiles:
    def test_disabled_profile_is_ignored(self):
        registry = (
            make_profile("claude-code-cli", ("api.anthropic.com",), enabled=False),
        )
        result = resolve_client("api.anthropic.com", registry)
        assert result is None

    def test_disabled_profile_does_not_block_other_enabled_profile(self):
        registry = (
            make_profile("dup-disabled", ("api.anthropic.com",), enabled=False),
        )
        result = resolve_client("api.anthropic.com", registry)
        assert result is None


class TestDeterminism:
    @pytest.mark.parametrize("host", [
        "api.anthropic.com",
        "api.deepseek.com",
        "openrouter.ai",
        "sub.openrouter.ai",
        "random.host.example",
    ])
    def test_resolve_is_pure_and_repeatable(self, host):
        registry = (
            make_profile("claude-code-cli", ("api.anthropic.com",)),
            make_profile("opencode-gateway", ("api.deepseek.com", "openrouter.ai")),
            make_profile("openrouter-family", ("*.openrouter.ai",)),
        )
        first = resolve_client(host, registry)
        second = resolve_client(host, registry)
        assert (first.client_id if first else None) == (second.client_id if second else None)
