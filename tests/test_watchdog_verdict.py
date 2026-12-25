"""F1.2/F2.2: вердикт watchdog — только после 3 подряд stale + живой HTTP-опрос.

kill вызывается ровно один раз и только когда: 3 consecutive stale
И HTTP мёртв. Один-два stale, свежий heartbeat между ними или живой
HTTP — kill запрещён.
"""

import asyncio
from unittest.mock import patch

import pytest

from mnemostroma import watchdog


@pytest.fixture(autouse=True)
def _clean_streak(monkeypatch, tmp_path):
    monkeypatch.setattr(watchdog, "_stale_streak", 0)
    hb = tmp_path / "daemon.heartbeat"
    hb.write_text("1", encoding="utf-8")
    monkeypatch.setattr(watchdog, "_HEARTBEAT_FILE", hb)
    yield
    watchdog._stale_streak = 0


def _ctx(hb_series, http_alive=True):
    return (
        patch.object(watchdog, "_heartbeat_ok", side_effect=hb_series),
        patch.object(watchdog, "_socket_responsive", return_value=True),
        patch.object(watchdog, "_daemon_http_alive", return_value=http_alive),
        patch.object(watchdog, "_kill"),
        patch.object(watchdog, "_clean_socket"),
    )


@pytest.mark.asyncio
async def test_two_stale_then_fresh_no_kill():
    hb, sock, http, kill, clean = _ctx([False, False, True])
    with hb, sock, http, kill as m_kill, clean:
        for _ in range(3):
            await watchdog._check_daemon(120)
        assert m_kill.call_count == 0
        assert watchdog._stale_streak == 0


@pytest.mark.asyncio
async def test_three_stale_http_alive_no_kill_and_reset():
    hb, sock, http, kill, clean = _ctx([False, False, False, False], http_alive=True)
    with hb, sock, http, kill as m_kill, clean:
        for _ in range(3):
            await watchdog._check_daemon(120)
        assert m_kill.call_count == 0
        await watchdog._check_daemon(120)  # streak был сброшен avert'ом
        assert m_kill.call_count == 0


@pytest.mark.asyncio
async def test_three_stale_http_dead_kill_once():
    hb, sock, http, kill, clean = _ctx([False, False, False], http_alive=False)
    with hb, sock, http, kill as m_kill, clean:
        for _ in range(3):
            await watchdog._check_daemon(120)
        assert m_kill.call_count == 1


@pytest.mark.asyncio
async def test_unresponsive_path_unchanged():
    """Нет ни heartbeat, ни сокета — одношаговый kill как раньше."""
    with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
         patch.object(watchdog, "_socket_responsive", return_value=False), \
         patch.object(watchdog, "_kill") as m_kill, \
         patch.object(watchdog, "_clean_socket"):
        await watchdog._check_daemon(120)
        assert m_kill.call_count == 1
