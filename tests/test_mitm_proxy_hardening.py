# SPDX-License-Identifier: FSL-1.1-MIT
"""Регрессии по трём отказам, которые сводили запросы к 000 / Connection error.

1. Нечитаемый конфиг откатывал прокси к безусловному MITM на любой хост.
2. Потолок времени жизни туннеля рубил долгие стримы на середине.
3. Ошибка одного релея оставляла второй сиротой писать в закрытый writer.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from mnemostroma.proxy.models import MitmProxyConfig
from mnemostroma.proxy.tunnel import _Activity, _idle_watchdog, _run_relays
from mnemostroma.proxy.validation import (
    MitmProxyCredentialLeakError,
    load_mitm_proxy_config_from_file,
)


# ── 1. fail-closed при сломанном конфиге ────────────────────────────────


def _run_with_config(tmp_path, monkeypatch, payload: str | None):
    """Дойти до момента, когда run() определился с _scoped_config, и вернуть его."""
    from mnemostroma.integration import mnemo_mitm_proxy as mod

    monkeypatch.setattr(mod, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(mod, "_CA_CERT", tmp_path / "ca.pem")
    monkeypatch.setattr(mod, "_CA_KEY", tmp_path / "ca.key")
    (tmp_path / "ca.pem").write_text("x")
    (tmp_path / "ca.key").write_text("x")
    if payload is not None:
        (tmp_path / "config.json").write_text(payload, encoding="utf-8")
    monkeypatch.setattr(mod, "_scoped_config", None, raising=False)

    async def _boom(*a, **kw):
        raise RuntimeError("stop-before-serve")

    monkeypatch.setattr(asyncio, "start_server", _boom)
    with pytest.raises(RuntimeError, match="stop-before-serve"):
        asyncio.run(mod.run(port=8764))
    return mod._scoped_config


def test_broken_config_disables_interception_instead_of_mitm_everything(
    tmp_path, monkeypatch
):
    cfg = _run_with_config(tmp_path, monkeypatch, "{ this is not json")
    assert cfg is not None, "None означает безусловный MITM — это и давало 000"
    assert cfg.clients == ()


def test_config_without_mitm_section_disables_interception(tmp_path, monkeypatch):
    cfg = _run_with_config(tmp_path, monkeypatch, json.dumps({"resources": {}}))
    assert cfg is not None
    assert cfg.clients == ()


def test_missing_config_file_disables_interception(tmp_path, monkeypatch):
    cfg = _run_with_config(tmp_path, monkeypatch, None)
    assert cfg is not None
    assert cfg.clients == ()


# ── 2. idle-таймаут не режет активный стрим ─────────────────────────────


@pytest.mark.asyncio
async def test_idle_watchdog_does_not_fire_while_traffic_flows():
    activity = _Activity()
    victim = asyncio.create_task(asyncio.sleep(3600))
    watchdog = asyncio.create_task(
        _idle_watchdog(activity, 0.05, [victim], "test-host")
    )
    # Стрим «идёт»: касаемся счётчика чаще, чем истекает окно.
    for _ in range(6):
        await asyncio.sleep(0.02)
        activity.touch()
    assert not victim.done(), "долгий стрим с активностью не должен обрываться"
    watchdog.cancel()
    victim.cancel()
    await asyncio.gather(watchdog, victim, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_watchdog_fires_on_real_silence():
    activity = _Activity()
    victim = asyncio.create_task(asyncio.sleep(3600))
    watchdog = asyncio.create_task(
        _idle_watchdog(activity, 0.05, [victim], "test-host")
    )
    await asyncio.sleep(0.2)
    assert victim.cancelled() or victim.done()
    watchdog.cancel()
    await asyncio.gather(watchdog, victim, return_exceptions=True)


# ── 3. упавший релей не оставляет сиблинга сиротой ──────────────────────


class _ExplodingReader:
    async def read(self, _n):
        raise OSError("upstream exploded")


class _SilentReader:
    async def read(self, _n):
        await asyncio.sleep(3600)
        return b""


class _EofReader:
    """Отдаёт EOF сразу — имитирует клиента, который дослал запрос."""

    async def read(self, _n):
        return b""


class _SlowStreamReader:
    """Отдаёт чанки с паузами — имитирует долгий ответ LLM."""

    def __init__(self, chunks: int = 4, delay: float = 0.02):
        self._left = chunks
        self._delay = delay

    async def read(self, _n):
        if self._left <= 0:
            return b""
        self._left -= 1
        await asyncio.sleep(self._delay)
        return b"token"


class _NullWriter:
    def write(self, _data):
        pass

    async def drain(self):
        pass

    def write_eof(self):
        pass


@pytest.mark.asyncio
async def test_failing_relay_does_not_leave_sibling_running():
    before = len(asyncio.all_tasks())
    await asyncio.wait_for(
        _run_relays(
            _ExplodingReader(),
            _NullWriter(),
            _SilentReader(),
            _NullWriter(),
            0.0,
            "example.test",
            443,
        ),
        timeout=2.0,
    )
    await asyncio.sleep(0)
    assert len(asyncio.all_tasks()) <= before, "сиблинг-релей остался висеть"


@pytest.mark.asyncio
async def test_half_close_does_not_cut_the_response_stream():
    """EOF со стороны запроса не должен обрывать идущий ответ."""
    response = _SlowStreamReader(chunks=4, delay=0.02)
    await asyncio.wait_for(
        _run_relays(
            _EofReader(),
            _NullWriter(),
            response,
            _NullWriter(),
            0.0,
            "example.test",
            443,
        ),
        timeout=2.0,
    )
    assert response._left == 0, "ответ был обрезан на середине"


# ── 4. секрет в реестре прокси отвергается ──────────────────────────────


def test_api_key_in_client_entry_is_rejected(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "mitm_proxy": {
                    "clients": [
                        {
                            "client_id": "leaky",
                            "match_hosts": ["api.example.com"],
                            "capture_mode": "passthrough",
                            "api_key": "sk-should-never-be-here",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(MitmProxyCredentialLeakError):
        load_mitm_proxy_config_from_file(path)


def test_clean_config_still_loads(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "mitm_proxy": {
                    "unmatched_host_action": "passthrough",
                    "clients": [
                        {
                            "client_id": "ok",
                            "match_hosts": ["api.example.com"],
                            "capture_mode": "passthrough",
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_mitm_proxy_config_from_file(path)
    assert isinstance(cfg, MitmProxyConfig)
    assert cfg.clients[0].client_id == "ok"
