"""K1.2: snapshot берёт URL из canonical store при отсутствии flat (2026-11-11).

Контекст: flat-алиас tunnel_url удаляют serveo-stop/cli-stop/stale-cleanup,
а cloudflare-туннель в attach-mode продолжает работать. Трей показывал DEAD.
"""

import pytest

from mnemostroma.integration.tunnel import state as S
from mnemostroma.integration.tunnel.state import TunnelState, read_snapshot


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "_URL_FILE", tmp_path / "tunnel_url")
    monkeypatch.setattr(S, "_PID_FILE", tmp_path / "serveo_tunnel.pid")
    monkeypatch.setattr(S, "_URLS_DIR", tmp_path / "tunnel_urls")
    (tmp_path / "tunnel_urls").mkdir()
    monkeypatch.setattr(S, "tunnel_unit_active", lambda: False)
    monkeypatch.setattr(S, "_find_own_tunnel_pid", lambda: None)
    return tmp_path


def _write_canonical(tmp_path, name, text):
    p = tmp_path / "tunnel_urls" / name
    p.write_text(text, encoding="utf-8")
    return p


def test_flat_and_canonical__flat_wins(isolated, monkeypatch):
    monkeypatch.setattr(S, "tunnel_unit_active", lambda: True)
    (isolated / "tunnel_url").write_text("https://flat.example\n", encoding="utf-8")
    _write_canonical(isolated, "user-a.txt", "https://canon.example\n")
    snap = read_snapshot()
    assert snap.url == "https://flat.example"


def test_only_canonical__url_present(isolated, monkeypatch):
    monkeypatch.setattr(S, "tunnel_unit_active", lambda: True)
    _write_canonical(isolated, "user-a.txt", "https://mem.example.com\n")
    snap = read_snapshot()
    assert snap.url == "https://mem.example.com"
    # no pid file, but the service is starting → STALE with the URL
    assert snap.state == TunnelState.STALE


def test_nothing__dead(isolated):
    snap = read_snapshot()
    assert snap.url is None
    assert snap.state == TunnelState.DEAD


def test_canonical_empty__dead(isolated):
    _write_canonical(isolated, "user-a.txt", "\n   \n")
    snap = read_snapshot()
    assert snap.url is None
    assert snap.state == TunnelState.DEAD


def test_stale_pid_cleans_flat_unchanged(isolated):
    """Инвариант _cleanup_stale_files: мёртвый pid + flat → оба удалены, DEAD."""
    (isolated / "serveo_tunnel.pid").write_text("99999999", encoding="utf-8")
    (isolated / "tunnel_url").write_text("https://flat.example\n", encoding="utf-8")
    snap = read_snapshot()
    assert snap.state == TunnelState.DEAD
    assert not (isolated / "tunnel_url").exists()
    assert not (isolated / "serveo_tunnel.pid").exists()
