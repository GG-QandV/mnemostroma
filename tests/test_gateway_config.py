# SPDX-License-Identifier: FSL-1.1-MIT
"""
Тесты Gateway R1 configuration schema и валидации.
Запуск: pytest tests/test_gateway_config.py -v
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

from mnemostroma.gateway.config import (
    GatewayConfig,
    GatewayLimitsConfig,
    GatewayOutboxConfig,
)
from mnemostroma.gateway.errors import (
    GatewayConfigError,
    GatewayProfileError,
    ModelNotFoundError,
)
from mnemostroma.gateway.models import GatewayProfile
from mnemostroma.gateway.routing import ModelRouter
from mnemostroma.gateway.policy import validate_gateway_config
from mnemostroma.gateway.policy import validate_gateway_config

# ══════════════════════════════════════════════════════════════════════
# Defaults
# ══════════════════════════════════════════════════════════════════════


class TestGatewayDefaults:
    def test_gateway_disabled_by_default(self):
        cfg = GatewayConfig()
        assert cfg.enabled is False
        assert cfg.port == 8780
        assert cfg.host == "127.0.0.1"
        assert cfg.auth_mode == "local_bearer"
        assert cfg.token_env == "MNEMO_GATEWAY_TOKEN"

    def test_limits_defaults(self):
        cfg = GatewayLimitsConfig()
        assert cfg.max_request_bytes == 8 * 1024 * 1024
        assert cfg.max_concurrent_streams == 16
        assert cfg.max_context_tokens == 600

    def test_outbox_defaults(self):
        cfg = GatewayOutboxConfig()
        assert cfg.batch_size == 25
        assert cfg.max_attempts == 12
        assert cfg.retention_hours == 168

    def test_gateway_defaults_disabled(self):
        cfg = _load_config({})
        assert cfg.gateway is not None
        assert cfg.gateway.enabled is False


# ══════════════════════════════════════════════════════════════════════
# Loading
# ══════════════════════════════════════════════════════════════════════


class TestGatewayLoading:
    def test_gateway_explicit_config_loads(self):
        data = {
            "gateway": {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8780,
                "auth_mode": "local_bearer",
                "token_env": "MY_GATEWAY_TOKEN",
                "limits": {
                    "max_request_bytes": 4194304,
                    "max_concurrent_streams": 8,
                    "max_context_tokens": 512,
                    "connect_timeout_sec": 5.0,
                    "first_byte_timeout_sec": 30.0,
                    "stream_idle_timeout_sec": 150.0,
                },
                "outbox": {
                    "batch_size": 10,
                    "max_attempts": 5,
                    "retention_hours": 72,
                },
            }
        }
        cfg = _load_config(data)
        assert cfg.gateway is not None
        assert cfg.gateway.enabled is True
        assert cfg.gateway.port == 8780
        assert cfg.gateway.limits.max_request_bytes == 4194304
        assert cfg.gateway.outbox.batch_size == 10

    def test_legacy_config_remains_loadable(self):
        cfg = _load_config_without_gateway()
        assert cfg.gateway is None
        assert cfg.resources.session_window_size == 200


# ══════════════════════════════════════════════════════════════════════
# Port validation
# ══════════════════════════════════════════════════════════════════════


class TestPortValidation:
    @pytest.mark.parametrize("bad_port", [8762, 8765, 8766, 8767, 8768])
    def test_gateway_rejects_reserved_ports(self, bad_port):
        cfg = GatewayConfig(port=bad_port)
        with pytest.raises(GatewayConfigError, match="reserved"):
            validate_gateway_config(cfg)

    def test_gateway_accepts_free_port(self):
        cfg = GatewayConfig(port=8780)
        validate_gateway_config(cfg)

    def test_gateway_rejects_port_zero(self):
        cfg = GatewayConfig(port=0)
        with pytest.raises(GatewayConfigError, match="1–65535"):
            validate_gateway_config(cfg)

    def test_gateway_rejects_port_negative(self):
        cfg = GatewayConfig(port=-1)
        with pytest.raises(GatewayConfigError, match="1–65535"):
            validate_gateway_config(cfg)

    def test_gateway_rejects_port_out_of_range(self):
        cfg = GatewayConfig(port=70000)
        with pytest.raises(GatewayConfigError, match="1–65535"):
            validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Host validation
# ══════════════════════════════════════════════════════════════════════


class TestHostValidation:
    @pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.168.1.1", "10.0.0.1", "example.com", "*"])
    def test_gateway_rejects_non_loopback_host(self, bad_host):
        cfg = GatewayConfig(host=bad_host)
        with pytest.raises(GatewayConfigError, match="loopback"):
            validate_gateway_config(cfg)

    @pytest.mark.parametrize("good_host", ["127.0.0.1", "::1", "localhost"])
    def test_gateway_accepts_loopback_host(self, good_host):
        cfg = GatewayConfig(host=good_host)
        validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Auth validation
# ══════════════════════════════════════════════════════════════════════


class TestAuthValidation:
    def test_gateway_auth_required_on_loopback_default(self):
        cfg = GatewayConfig()
        assert cfg.auth_mode == "local_bearer"
        validate_gateway_config(cfg)

    def test_gateway_rejects_invalid_auth_mode(self):
        cfg = GatewayConfig(auth_mode="basic")
        with pytest.raises(GatewayConfigError, match="auth_mode"):
            validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Memory config validation
# ══════════════════════════════════════════════════════════════════════


class TestMemoryConfig:
    def test_memory_mode_defaults_to_off(self):
        cfg = GatewayConfig()
        assert cfg.memory_mode == "off"

    def test_memory_mode_accepts_planned(self):
        cfg = GatewayConfig(memory_mode="planned")
        assert cfg.memory_mode == "planned"

    def test_memory_mode_rejects_unknown_value(self):
        cfg = GatewayConfig(memory_mode="on")
        with pytest.raises(GatewayConfigError, match="memory_mode"):
            validate_gateway_config(cfg)

    def test_memory_max_tokens_requires_positive_integer(self):
        cfg = GatewayConfig(memory_mode="planned", memory_max_tokens=0)
        with pytest.raises(GatewayConfigError, match="positive"):
            validate_gateway_config(cfg)

    def test_memory_max_tokens_rejects_over_hard_cap(self):
        cfg = GatewayConfig(memory_mode="planned", memory_max_tokens=5000)
        with pytest.raises(GatewayConfigError, match="hard cap"):
            validate_gateway_config(cfg)

    def test_memory_max_tokens_default(self):
        cfg = GatewayConfig()
        assert cfg.memory_max_tokens == 600


# ══════════════════════════════════════════════════════════════════════
# Provider config validation
# ══════════════════════════════════════════════════════════════════════


class TestProviderConfig:
    def test_provider_mode_defaults_disabled(self):
        cfg = GatewayConfig()
        assert cfg.provider_mode == "disabled"

    def test_provider_configured_requires_base_url(self):
        cfg = GatewayConfig(provider_mode="configured")
        with pytest.raises(GatewayConfigError, match="provider_base_url"):
            validate_gateway_config(cfg)

    def test_provider_configured_requires_token_env(self):
        cfg = GatewayConfig(
            provider_mode="configured",
            provider_base_url="https://api.openai.com/v1",
        )
        with pytest.raises(GatewayConfigError, match="provider_token_env"):
            validate_gateway_config(cfg)

    def test_provider_token_env_name_is_validated(self):
        cfg = GatewayConfig(
            provider_mode="configured",
            provider_base_url="https://api.openai.com/v1",
            provider_token_env="invalid!",
        )
        with pytest.raises(GatewayConfigError, match="provider_token_env"):
            validate_gateway_config(cfg)

    def test_provider_token_env_accepts_valid_name(self):
        cfg = GatewayConfig(
            provider_mode="configured",
            provider_base_url="https://api.openai.com/v1",
            provider_token_env="OPENAI_API_KEY",
        )
        validate_gateway_config(cfg)

    def test_provider_base_url_accepts_https(self):
        cfg = GatewayConfig(
            provider_mode="configured",
            provider_base_url="https://api.openai.com/v1",
            provider_token_env="OPENAI_KEY",
        )
        validate_gateway_config(cfg)

    def test_provider_base_url_accepts_loopback_http(self):
        for url in ["http://127.0.0.1:8080", "http://localhost:8765", "http://[::1]:8080"]:
            cfg = GatewayConfig(
                provider_mode="configured",
                provider_base_url=url,
                provider_token_env="OPENAI_KEY",
            )
            validate_gateway_config(cfg)

    def test_provider_base_url_rejects_remote_http(self):
        cfg = GatewayConfig(
            provider_mode="configured",
            provider_base_url="http://api.openai.com/v1",
            provider_token_env="OPENAI_KEY",
        )
        with pytest.raises(GatewayConfigError, match="provider_base_url is invalid"):
            validate_gateway_config(cfg)

    def test_provider_base_url_rejects_userinfo_query_fragment(self):
        for bad in [
            "https://token@api.openai.com/v1",
            "https://api.openai.com/v1?key=val",
            "https://api.openai.com/v1#frag",
        ]:
            cfg = GatewayConfig(
                provider_mode="configured",
                provider_base_url=bad,
                provider_token_env="OPENAI_KEY",
            )
            with pytest.raises(GatewayConfigError):
                validate_gateway_config(cfg)

    def test_provider_base_url_normalizes_trailing_slash(self):
        cfg = GatewayConfig.from_dict({
            "provider_mode": "configured",
            "provider_base_url": "https://api.openai.com/v1/",
            "provider_token_env": "OPENAI_KEY",
        })
        validate_gateway_config(cfg)
        assert cfg.provider_base_url == "https://api.openai.com/v1"

    def test_provider_timeout_requires_finite_positive_bounded_value(self):
        for bad in [0, -1, 0.5, 121, 200]:
            cfg = GatewayConfig(
                provider_mode="configured",
                provider_base_url="https://api.openai.com/v1",
                provider_token_env="OPENAI_KEY",
                provider_timeout_seconds=bad,
            )
            with pytest.raises(GatewayConfigError, match="timeout"):
                validate_gateway_config(cfg)

    def test_provider_timeout_accepts_valid_range(self):
        for val in [1, 30, 120, 5.5]:
            cfg = GatewayConfig(
                provider_mode="configured",
                provider_base_url="https://api.openai.com/v1",
                provider_token_env="OPENAI_KEY",
                provider_timeout_seconds=val,
            )
            validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Limits validation
# ══════════════════════════════════════════════════════════════════════


class TestLimitsValidation:
    @pytest.mark.parametrize("field,val", [
        ("max_request_bytes", 0),
        ("max_concurrent_streams", -1),
        ("max_context_tokens", 0),
        ("connect_timeout_sec", 0.0),
        ("first_byte_timeout_sec", -5.0),
        ("stream_idle_timeout_sec", -0.1),
    ])
    def test_gateway_rejects_invalid_limits(self, field, val):
        kwargs = {field: val}
        limits = GatewayLimitsConfig(**kwargs)
        cfg = GatewayConfig(limits=limits)
        with pytest.raises(GatewayConfigError, match="positive"):
            validate_gateway_config(cfg)

    def test_gateway_rejects_excessive_token_budget(self):
        limits = GatewayLimitsConfig(max_context_tokens=5000)
        cfg = GatewayConfig(limits=limits)
        with pytest.raises(GatewayConfigError, match="hard cap"):
            validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Token env validation
# ══════════════════════════════════════════════════════════════════════


class TestTokenEnvValidation:
    @pytest.mark.parametrize("bad_name", ["", "123abc", "with-dashes", "with spaces"])
    def test_gateway_rejects_invalid_token_env(self, bad_name):
        cfg = GatewayConfig(token_env=bad_name)
        with pytest.raises(GatewayConfigError, match="environment variable"):
            validate_gateway_config(cfg)

    def test_gateway_accepts_valid_token_env(self):
        cfg = GatewayConfig(token_env="MNEMO_GATEWAY_TOKEN")
        validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Credential key prohibition
# ══════════════════════════════════════════════════════════════════════


class TestCredentialProhibition:
    def test_gateway_rejects_literal_secrets_in_profiles(self):
        cfg = GatewayConfig(profiles={"default": {"api_key": "sk-xxx"}})
        with pytest.raises(GatewayProfileError, match="disallowed"):
            validate_gateway_config(cfg)

    def test_gateway_rejects_nested_secrets(self):
        cfg = GatewayConfig(profiles={"default": {"auth": {"api_key": "sk-xxx"}}})
        with pytest.raises(GatewayProfileError, match="disallowed"):
            validate_gateway_config(cfg)

    def test_gateway_allows_safe_provider_config(self):
        from mnemostroma.gateway.models import GatewayProfile
        profile = GatewayProfile(
            provider_id="anthropic",
            protocol="openai-compatible",
            base_url="https://api.anthropic.com",
            credential_env="ANTHROPIC_API_KEY",
            exposed_models=("claude-4",),
        )
        cfg = GatewayConfig(providers={"anthropic": profile})
        validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# Profile immutability
# ══════════════════════════════════════════════════════════════════════


class TestProfileImmutability:
    def test_gateway_profile_is_immutable(self):
        from dataclasses import FrozenInstanceError

        from mnemostroma.gateway.models import FailureMode, GatewayProfile, MemoryMode
        p = GatewayProfile(
            provider_id="test",
            protocol="openai-compatible",
            base_url="https://api.test.com/v1",
            credential_env="TEST_KEY",
            exposed_models=("test-model",),
        )
        assert p.failure_mode == FailureMode.OPEN
        assert p.memory_mode == MemoryMode.READ_ONLY
        with pytest.raises(FrozenInstanceError):
            p.provider_id = "changed"  # type: ignore[reportGeneralTypeIssues]


# ══════════════════════════════════════════════════════════════════════
# from_dict parsing: exposed_models, allowed_hosts, backward compat
# ══════════════════════════════════════════════════════════════════════


def test_from_dict_parses_exposed_models_as_tuple():
    cfg = GatewayConfig.from_dict({
        "providers": {
            "ds": {
                "provider_id": "ds",
                "protocol": "openai",
                "base_url": "https://api.deepseek.com/v1",
                "credential_env": "K",
                "allowed_hosts": ["api.deepseek.com"],
                "exposed_models": ["deepseek-chat", "deepseek-reasoner"],
                "enabled": True,
            }
        }
    })
    profile = cfg.providers["ds"]
    assert isinstance(profile, GatewayProfile)
    assert isinstance(profile.exposed_models, tuple)
    assert profile.exposed_models == ("deepseek-chat", "deepseek-reasoner")


def test_from_dict_defaults_exposed_models_to_empty_tuple():
    cfg = GatewayConfig.from_dict({
        "providers": {
            "noop": {
                "provider_id": "noop",
                "protocol": "openai",
                "base_url": "https://example.com/v1",
                "credential_env": "K",
                "enabled": False,
            }
        }
    })
    assert cfg.providers["noop"].exposed_models == ()
    assert cfg.providers["noop"].allowed_hosts == ()


def test_from_dict_rejects_invalid_provider_base_url_with_provider_context():
    with pytest.raises(GatewayConfigError, match="providers.bad"):
        GatewayConfig.from_dict({
            "providers": {
                "bad": {
                    "provider_id": "bad",
                    "protocol": "openai",
                    "base_url": "not a url",
                    "credential_env": "X",
                    "exposed_models": ["m1"],
                    "enabled": True,
                }
            }
        })


def test_from_dict_allows_missing_allowed_hosts_backward_compat():
    cfg = GatewayConfig.from_dict({
        "providers": {
            "legacy": {
                "provider_id": "legacy",
                "protocol": "openai",
                "base_url": "https://anything.example.com/v1",
                "credential_env": "X",
                "exposed_models": ["m1"],
                "enabled": True,
            }
        }
    })
    assert cfg.providers["legacy"].allowed_hosts == ()


# ══════════════════════════════════════════════════════════════════════
# validate_gateway_config: exposed_models rules + duplicate model_id
# ══════════════════════════════════════════════════════════════════════


def _base_config(**providers_kwargs) -> GatewayConfig:
    return GatewayConfig.from_dict({"providers": providers_kwargs})


def test_validate_rejects_enabled_provider_without_exposed_models():
    cfg = _base_config(deepseek={
        "provider_id": "deepseek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "credential_env": "K",
        "allowed_hosts": ["api.deepseek.com"],
        "exposed_models": [],
        "enabled": True,
    })
    with pytest.raises(GatewayConfigError, match="exposed_models"):
        validate_gateway_config(cfg)


def test_validate_allows_disabled_provider_without_exposed_models():
    cfg = _base_config(unused={
        "provider_id": "unused",
        "protocol": "openai",
        "base_url": "https://example.com/v1",
        "credential_env": "X",
        "exposed_models": [],
        "enabled": False,
    })
    validate_gateway_config(cfg)


# ══════════════════════════════════════════════════════════════════════
# ModelRouter: ADR-004 model-based resolution
# ══════════════════════════════════════════════════════════════════════


def _profile(provider_id: str, models: tuple[str, ...], enabled: bool = True, protocol: str = "openai") -> GatewayProfile:
    return GatewayProfile(
        provider_id=provider_id,
        protocol=protocol,
        base_url=f"https://{provider_id}.example.com/v1",
        credential_env="K",
        allowed_hosts=(f"{provider_id}.example.com",),
        exposed_models=models,
        enabled=enabled,
    )


def test_model_router_resolves_correct_provider():
    providers = {
        "deepseek": _profile("deepseek", ("deepseek-chat",)),
        "groq": _profile("groq", ("llama-3.1-70b",)),
    }
    router = ModelRouter(providers)
    route = router.resolve("deepseek-chat")
    assert route.provider_id == "deepseek"
    assert route.protocol == "openai"


def test_model_router_raises_on_unknown_model():
    router = ModelRouter({"ds": _profile("ds", ("deepseek-chat",))})
    with pytest.raises(ModelNotFoundError):
        router.resolve("gpt-5-nonexistent")


def test_model_router_skips_disabled_providers():
    providers = {"ds": _profile("ds", ("deepseek-chat",), enabled=False)}
    router = ModelRouter(providers)
    with pytest.raises(ModelNotFoundError):
        router.resolve("deepseek-chat")


def test_model_router_skips_duplicate_model_id():
    providers = {
        "deepseek": _profile("deepseek", ("shared-model",)),
        "openrouter": _profile("openrouter", ("shared-model",)),
    }
    router = ModelRouter(providers)
    route = router.resolve("shared-model")
    assert route.provider_id == "deepseek"


def test_model_router_all_routes_returns_full_index():
    router = ModelRouter({"p1": _profile("p1", ("m1", "m2"))})
    assert set(router.all_routes().keys()) == {"m1", "m2"}


# ══════════════════════════════════════════════════════════════════════
# Default config file loading
# ══════════════════════════════════════════════════════════════════════


class TestDefaultConfig:
    def test_default_config_loads(self):
        cfg_path = Path(__file__).parent.parent / "src" / "mnemostroma" / "config_default.json"
        from mnemostroma.config import Config
        cfg = Config.load(cfg_path)
        assert cfg.gateway is not None
        assert cfg.gateway.enabled is False
        assert cfg.gateway.port == 8780
        assert cfg.gateway.limits.max_request_bytes == 8 * 1024 * 1024
        assert cfg.gateway.outbox.retention_hours == 168


# ══════════════════════════════════════════════════════════════════════
# Allowed hosts validation
# ══════════════════════════════════════════════════════════════════════


class TestAllowedHosts:
    def test_validate_allowed_host_passes_when_host_matches(self):
        from mnemostroma.gateway.provider_url_policy import validate_allowed_host
        validate_allowed_host("https://api.deepseek.com/v1", ("api.deepseek.com",))

    def test_validate_allowed_host_rejects_mismatched_host(self):
        from mnemostroma.gateway.provider_url_policy import validate_allowed_host
        with pytest.raises(GatewayConfigError):
            validate_allowed_host("https://evil.example.com/v1", ("api.deepseek.com",))

    def test_validate_allowed_host_skips_check_when_empty_allowlist(self):
        from mnemostroma.gateway.provider_url_policy import validate_allowed_host
        validate_allowed_host("https://anything.example.com/v1", ())

    def test_from_dict_enforces_allowed_hosts_on_provider_parse(self):
        with pytest.raises(GatewayConfigError, match="providers.deepseek"):
            GatewayConfig.from_dict({
                "providers": {
                    "deepseek": {
                        "provider_id": "deepseek",
                        "protocol": "openai",
                        "base_url": "https://malicious-mirror.example.com/v1",
                        "credential_env": "DEEPSEEK_API_KEY",
                        "allowed_hosts": ["api.deepseek.com"],
                        "exposed_models": ["deepseek-chat"],
                        "enabled": True,
                    }
                }
            })

    def test_from_dict_parses_allowed_hosts_as_tuple(self):
        cfg = GatewayConfig.from_dict({
            "providers": {
                "deepseek": {
                    "provider_id": "deepseek",
                    "protocol": "openai",
                    "base_url": "https://api.deepseek.com/v1",
                    "credential_env": "DEEPSEEK_API_KEY",
                    "allowed_hosts": ["api.deepseek.com"],
                    "exposed_models": ["deepseek-chat"],
                    "enabled": True,
                }
            }
        })
        profile = cfg.providers["deepseek"]
        assert isinstance(profile.allowed_hosts, tuple)
        assert profile.allowed_hosts == ("api.deepseek.com",)


# ══════════════════════════════════════════════════════════════════════
# Helpers
# ══════════════════════════════════════════════════════════════════════


def _load_config(data: dict) -> object:
    """Minimal Config loader that uses config_default.json as base."""
    from mnemostroma.config import Config

    cfg_path = Path(__file__).parent.parent / "src" / "mnemostroma" / "config_default.json"
    with open(cfg_path) as f:
        base = json.load(f)

    def _deep_merge(base: dict, overlay: dict) -> dict:
        result = dict(base)
        for k, v in overlay.items():
            if k in result and isinstance(result[k], dict) and isinstance(v, dict):
                result[k] = {**result[k], **v}
            else:
                result[k] = v
        return result

    merged = _deep_merge(base, data)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(merged, f)
        tmp = f.name
    try:
        return Config.load(tmp)
    finally:
        os.unlink(tmp)


def _load_config_without_gateway() -> object:
    """Load config_default.json with gateway section stripped."""
    from mnemostroma.config import Config

    cfg_path = Path(__file__).parent.parent / "src" / "mnemostroma" / "config_default.json"
    with open(cfg_path) as f:
        data = json.load(f)
    data.pop("gateway", None)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(data, f)
        tmp = f.name
    try:
        return Config.load(tmp)
    finally:
        os.unlink(tmp)
    """Minimal Config loader that uses config_default.json as base."""
    from mnemostroma.config import Config

    cfg_path = Path(__file__).parent.parent / "src" / "mnemostroma" / "config_default.json"
    with open(cfg_path) as f:
        base = json.load(f)

    def _deep_merge(base: dict, overlay: dict) -> dict:
        result = dict(base)
        for k, v in overlay.items():
            if k in result and isinstance(result[k], dict) and isinstance(v, dict):
                result[k] = {**result[k], **v}
            else:
                result[k] = v
        return result

    merged = _deep_merge(base, data)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(merged, f)
        tmp = f.name
    try:
        return Config.load(tmp)
    finally:
        os.unlink(tmp)
