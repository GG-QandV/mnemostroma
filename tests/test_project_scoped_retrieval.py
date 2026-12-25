# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import pytest

from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.tools.read import _match_project


def make_sb(sid, project_id, created_at=1000):
    return SessionBrief(
        session_id=sid, brief="b", tags=[], importance="background",
        score=0.0, resolution=1.0, created_at=created_at, project_id=project_id,
    )


def test_match_project_same_project():
    sb = make_sb("s1", "proj-a")
    assert _match_project(sb, "proj-a", cross_project=False) is True


def test_match_project_different_project():
    sb = make_sb("s1", "proj-a")
    assert _match_project(sb, "proj-b", cross_project=False) is False


def test_match_project_none_tagged_always_matches():
    sb = make_sb("s1", None)
    assert _match_project(sb, "proj-a", cross_project=False) is True


def test_match_project_cross_project_bypasses_filter():
    sb = make_sb("s1", "proj-a")
    assert _match_project(sb, "proj-b", cross_project=True) is True


def test_match_project_no_filter_requested():
    sb = make_sb("s1", "proj-a")
    assert _match_project(sb, None, cross_project=False) is True


@pytest.mark.asyncio
async def test_ctx_recent_filters_by_project(monkeypatch):
    class FakeCtx:
        session_repo = None
        ram_index = {
            "s1": make_sb("s1", "proj-a", created_at=9999999999),
            "s2": make_sb("s2", "proj-b", created_at=9999999999),
            "s3": make_sb("s3", None, created_at=9999999999),
        }
        config = None

    async def fake_log_event(*args, **kwargs):
        return None
    monkeypatch.setattr("mnemostroma.tools.read.log_event", fake_log_event, raising=False)

    from mnemostroma.tools.read import ctx_recent
    ctx = FakeCtx()
    results = await ctx_recent(ctx=ctx, days=9999, project_id="proj-a")
    ids = {r.session_id for r in results}
    assert ids == {"s1", "s3"}
    assert "s2" not in ids


@pytest.mark.asyncio
async def test_ctx_recent_cross_project_returns_all(monkeypatch):
    class FakeCtx:
        session_repo = None
        ram_index = {
            "s1": make_sb("s1", "proj-a", created_at=9999999999),
            "s2": make_sb("s2", "proj-b", created_at=9999999999),
        }
        config = None

    async def fake_log_event(*args, **kwargs):
        return None
    monkeypatch.setattr("mnemostroma.tools.read.log_event", fake_log_event, raising=False)

    from mnemostroma.tools.read import ctx_recent
    ctx = FakeCtx()
    results = await ctx_recent(ctx=ctx, days=9999, project_id="proj-a", cross_project=True)
    ids = {r.session_id for r in results}
    assert ids == {"s1", "s2"}
