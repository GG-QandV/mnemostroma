# SPDX-License-Identifier: FSL-1.1-MIT
"""Dynamic ONNX baseline: model weights must never look evictable.

The old baseline was a single RSS snapshot at bootstrap. Models load lazily, so
their weights landed on the evictable side of
`evictable_mb = rss - baseline` (Dissolver) and sessions were evicted to free
memory that eviction cannot touch.
"""
import pytest

from mnemostroma.models import footprint


@pytest.fixture(autouse=True)
def _clean_registry():
    footprint.reset()
    yield
    footprint.reset()


def test_measure_records_positive_delta():
    import mmap

    # Anonymous mmap, not heap: bytearray() can reuse pages freed by earlier
    # tests without moving RSS, which made this test flaky in a full run.
    # A fresh private mapping commits on write, deterministically.
    size = 24 * 1024 * 1024
    with footprint.measure("m1"):
        region = mmap.mmap(-1, size)
        region[:] = b"\x01" * size
    assert region is not None
    total = footprint.total_mb()
    assert total > 10.0, f"expected the allocation to show up, got {total} MB"
    region.close()


def test_release_removes_footprint():
    with footprint.measure("m1"):
        _ = bytearray(24 * 1024 * 1024)
    footprint.release("m1")
    assert footprint.total_mb() == 0.0
    assert "m1" not in footprint.snapshot()


def test_release_unknown_name_is_noop():
    footprint.release("never-registered")
    assert footprint.total_mb() == 0.0


def test_remeasure_replaces_not_accumulates():
    """A reloaded model has one footprint, not two."""
    for _ in range(3):
        with footprint.measure("same"):
            _ = bytearray(8 * 1024 * 1024)
    assert len(footprint.snapshot()) == 1


def test_totals_sum_across_models():
    with footprint.measure("a"):
        a = bytearray(16 * 1024 * 1024)
    with footprint.measure("b"):
        b = bytearray(16 * 1024 * 1024)
    assert a is not None and b is not None
    snap = footprint.snapshot()
    assert set(snap) == {"a", "b"}
    assert footprint.total_mb() == pytest.approx(sum(snap.values()))


# ── SystemContext integration ────────────────────────────────────────────────

def _ctx():
    from pathlib import Path

    from mnemostroma.config import Config
    from mnemostroma.core import SystemContext
    config = Config.load(Path(__file__).parent.parent / "config.json")
    return SystemContext(config=config)


def test_baseline_total_follows_loaded_models():
    """Injecting the footprint directly: RSS deltas are allocator-dependent, the
    arithmetic this test guards is not."""
    ctx = _ctx()
    ctx.onnx_baseline_mb = 100.0
    assert ctx.onnx_baseline_total_mb == 100.0

    footprint._footprints["model"] = 130.0
    assert ctx.onnx_baseline_total_mb == pytest.approx(230.0)

    footprint.release("model")
    assert ctx.onnx_baseline_total_mb == 100.0


def test_set_baseline_excludes_already_measured_models():
    """Model memory is counted once — by footprint, not twice via the snapshot.

    A snapshot taken while a model is loaded must record only the process part,
    so that releasing and re-loading the model does not inflate the baseline.
    """
    ctx = _ctx()
    footprint._footprints["model"] = 5.0
    ctx.set_onnx_baseline()

    assert ctx.onnx_baseline_ready
    assert ctx.onnx_baseline_total_mb == pytest.approx(ctx.onnx_baseline_mb + 5.0)

    # Release: the baseline drops by exactly the model's share, not to zero.
    before = ctx.onnx_baseline_total_mb
    footprint.release("model")
    assert ctx.onnx_baseline_total_mb == pytest.approx(before - 5.0)
    assert ctx.onnx_baseline_mb > 0.0, "process part must survive a model release"
