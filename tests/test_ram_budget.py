"""Регресс: `ram_budget_mb` — источник правды (вариант 1, 2026-11-11).

До фикса ключ `ram_budget_mb` в config.json терялся в `filter_keys`
(поля не было в `ResourcesConfig`): conductor всегда видел 750 через
`getattr`-fallback, admin/metrics — 631.0 через `except`.
"""

import inspect
import logging
import sys
from types import SimpleNamespace

import pytest

from mnemostroma.config import ResourcesConfig


def _make_resources(**over):
    base = dict(
        session_window_size=200,
        content_max_blocks=500,
        ram_soft_limit_mb=1000,
        ram_hard_limit_mb=1050,
        ram_eviction_threshold=0.8,
        window_min=50,
        sqlite_cache_mb=64,
        sqlite_mmap_mb=256,
        db_growth_budget_mb_per_day=2.0,
    )
    base.update(over)
    return ResourcesConfig(**base)


def test_budget_field_exists_with_default_750():
    assert "ram_budget_mb" in inspect.signature(ResourcesConfig.__init__).parameters
    assert _make_resources().ram_budget_mb == 750.0


def test_explicit_budget_survives_filter_keys():
    """Эмулирует Config.load: filter_keys пропускает только известные поля."""
    data = {"ram_budget_mb": 1050.0, "unknown_key": 1}
    kept = {
        k: v
        for k, v in data.items()
        if k in inspect.signature(ResourcesConfig.__init__).parameters
    }
    assert kept == {"ram_budget_mb": 1050.0}
    assert _make_resources(**kept).ram_budget_mb == 1050.0


def test_validate_uses_real_budget(caplog):
    from mnemostroma.conductor import Conductor

    cfg = SimpleNamespace(resources=_make_resources(ram_budget_mb=1050.0, session_window_size=1000))
    with caplog.at_level(logging.WARNING, logger="mnemostroma.conductor"):
        Conductor.__new__(Conductor)._validate_resource_config(cfg)
    assert "1050" in caplog.text
    assert "750" not in caplog.text


def test_validate_default_budget_still_750(caplog):
    from mnemostroma.conductor import Conductor

    cfg = SimpleNamespace(resources=_make_resources(session_window_size=1000))
    with caplog.at_level(logging.WARNING, logger="mnemostroma.conductor"):
        Conductor.__new__(Conductor)._validate_resource_config(cfg)
    assert "750" in caplog.text


def test_small_window_is_no_reason_for_a_warning(caplog):
    from mnemostroma.conductor import Conductor

    cfg = SimpleNamespace(resources=_make_resources(ram_budget_mb=1050.0))
    with caplog.at_level(logging.WARNING, logger="mnemostroma.conductor"):
        Conductor.__new__(Conductor)._validate_resource_config(cfg)
    assert caplog.text == ""
