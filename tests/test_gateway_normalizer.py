# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import pytest

from mnemostroma.gateway.errors import InvalidClientIdError
from mnemostroma.gateway.models import GatewayProfile, MemoryPolicy, UpstreamTarget
from mnemostroma.gateway.request_normalizer import (
    derive_conversation_id,
    normalize_openai_request,
    resolve_client_id,
)


def _profile(**kwargs) -> GatewayProfile:
    defaults = dict(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_env="X",
        exposed_models=("deepseek-chat",), enabled=True,
    )
    defaults.update(kwargs)
    return GatewayProfile(**defaults)


# ─── resolve_client_id ───────────────────────────────────────────────────


def test_resolve_client_id_uses_header_when_present():
    profile = _profile(match_client_ids=("opencode",))
    result = resolve_client_id({"x-mnemo-client-id": "claude-code"}, profile)
    assert result == "claude-code"


def test_resolve_client_id_falls_back_to_profile_default():
    profile = _profile(match_client_ids=("opencode",))
    result = resolve_client_id({}, profile)
    assert result == "opencode"


def test_resolve_client_id_falls_back_to_unknown():
    profile = _profile(match_client_ids=())
    result = resolve_client_id({}, profile)
    assert result == "unknown"


def test_resolve_client_id_strict_profile_raises_without_header():
    profile = _profile(require_client_id_header=True)
    with pytest.raises(InvalidClientIdError):
        resolve_client_id({}, profile)


def test_resolve_client_id_strict_profile_passes_with_header():
    profile = _profile(require_client_id_header=True)
    result = resolve_client_id({"x-mnemo-client-id": "cursor"}, profile)
    assert result == "cursor"


def test_resolve_client_id_strips_control_chars_from_header():
    profile = _profile()
    result = resolve_client_id({"x-mnemo-client-id": "opencode\x00\x07"}, profile)
    assert result == "opencode"


# ─── derive_conversation_id ──────────────────────────────────────────────


def test_derive_conversation_id_prefers_client_provided():
    cid, is_new = derive_conversation_id(
        client_provided_id="conv-123",
        client_id="opencode",
        workspace_id="/home/user/proj",
        provider_conversation_id=None,
    )
    assert cid == "conv-123"
    assert is_new is False


def test_derive_conversation_id_composite_fallback():
    cid, is_new = derive_conversation_id(
        client_provided_id=None,
        client_id="opencode",
        workspace_id="/home/user/proj",
        provider_conversation_id=None,
    )
    assert cid == "opencode//home/user/proj"
    assert is_new is False


def test_derive_conversation_id_new_uuid_when_insufficient_context():
    cid, is_new = derive_conversation_id(
        client_provided_id=None,
        client_id="opencode",
        workspace_id=None,
        provider_conversation_id=None,
    )
    assert is_new is True
    assert len(cid) == 36


def test_derive_conversation_id_never_uses_prompt_text():
    cid1, _ = derive_conversation_id(
        client_provided_id=None, client_id="opencode",
        workspace_id="/proj-a", provider_conversation_id=None,
    )
    cid2, _ = derive_conversation_id(
        client_provided_id=None, client_id="opencode",
        workspace_id="/proj-b", provider_conversation_id=None,
    )
    assert cid1 != cid2


# ─── normalize_openai_request ────────────────────────────────────────────


def test_normalize_openai_request_basic():
    profile = _profile(match_client_ids=("opencode",))
    upstream = UpstreamTarget(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_ref="DEEPSEEK_API_KEY",
        allowed_hosts=("api.deepseek.com",),
    )
    req = normalize_openai_request(
        body={
            "model": "deepseek-chat",
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Hello"},
            ],
            "stream": True,
        },
        headers={"x-mnemo-client-id": "opencode"},
        provider_id="deepseek",
        upstream=upstream,
        profile=profile,
        memory_policy=MemoryPolicy(),
    )
    assert req.client_id == "opencode"
    assert req.model == "deepseek-chat"
    assert req.stream is True
    assert len(req.system_parts) == 1
    assert req.system_parts[0].content == "Be concise."
    assert len(req.messages) == 1
    assert req.messages[0].role == "user"


def test_normalize_openai_request_strips_control_chars_in_message():
    profile = _profile(match_client_ids=("opencode",))
    upstream = UpstreamTarget(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_ref="X",
        allowed_hosts=(),
    )
    req = normalize_openai_request(
        body={
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": "hi\x00there\x07"}],
        },
        headers={},
        provider_id="deepseek",
        upstream=upstream,
        profile=profile,
        memory_policy=MemoryPolicy(),
    )
    assert req.messages[0].parts[0].content == "hithere"


def test_normalize_openai_request_preserves_newlines_and_tabs():
    profile = _profile(match_client_ids=("opencode",))
    upstream = UpstreamTarget(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_ref="X",
        allowed_hosts=(),
    )
    req = normalize_openai_request(
        body={"model": "m", "messages": [{"role": "user", "content": "line1\nline2\ttab"}]},
        headers={}, provider_id="deepseek", upstream=upstream,
        profile=profile, memory_policy=MemoryPolicy(),
    )
    assert "\n" in req.messages[0].parts[0].content
    assert "\t" in req.messages[0].parts[0].content


def test_normalize_openai_request_parses_tools():
    profile = _profile(match_client_ids=("opencode",))
    upstream = UpstreamTarget(
        provider_id="deepseek", protocol="openai",
        base_url="https://api.deepseek.com/v1", credential_ref="X",
        allowed_hosts=(),
    )
    req = normalize_openai_request(
        body={
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{
                "type": "function",
                "function": {"name": "search", "description": "search web", "parameters": {}},
            }],
        },
        headers={}, provider_id="deepseek", upstream=upstream,
        profile=profile, memory_policy=MemoryPolicy(),
    )
    assert len(req.tools) == 1
    assert req.tools[0].name == "search"
