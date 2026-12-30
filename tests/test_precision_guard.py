# SPDX-License-Identifier: FSL-1.1-MIT
"""Tests for Phase 11.D — Precision Guard."""

from mnemostroma.subconscious.precision_guard import (
    precision_extract,
    _derive_context_tag,
)


# ── precision_extract ─────────────────────────────────────────────────────────

def test_extract_link():
    artifacts = precision_extract("see https://api.example.com/v2/sessions for details")
    links = [a for a in artifacts if a["type"] == "link"]
    assert len(links) == 1
    assert links[0]["value"] == "https://api.example.com/v2/sessions"


def test_extract_version():
    artifacts = precision_extract("using mnemostroma v2.1.0 in production")
    versions = [a for a in artifacts if a["type"] == "version"]
    assert any(v["value"] == "v2.1.0" for v in versions)


def test_extract_number():
    artifacts = precision_extract("memory usage is 512 MB")
    numbers = [a for a in artifacts if a["type"] == "number"]
    assert len(numbers) == 1
    assert "512" in numbers[0]["value"]


def test_extract_no_artifacts():
    artifacts = precision_extract("hello world, no precision artifacts here")
    assert artifacts == []


def test_extract_skips_email_but_finds_hash():
    artifacts = precision_extract("contact user@example.com or commit abc1234def")
    types = {a["type"] for a in artifacts}
    assert "email" not in types
    assert "hash" in types  # Hashes are now valid precision artifacts (Phase 11.D)


# ── _derive_context_tag ───────────────────────────────────────────────────────

def test_context_tag_extracts_last_word():
    artifact = {"value": "https://api.example.com/v1"}
    text = "endpoint https://api.example.com/v1 is deprecated"
    tag = _derive_context_tag(artifact, text)
    assert tag == "endpoint"


def test_context_tag_unknown_when_no_prefix():
    artifact = {"value": "https://api.example.com/v1"}
    text = "https://api.example.com/v1 is here"
    tag = _derive_context_tag(artifact, text)
    assert tag == "unknown"


def test_context_tag_unknown_when_not_found():
    artifact = {"value": "https://missing.com"}
    tag = _derive_context_tag(artifact, "some other text")
    assert tag == "unknown"
