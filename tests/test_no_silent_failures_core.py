"""Failures that used to be swallowed are now visible, or are narrowly expected."""
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mnemostroma import ipc_pool, watchdog
from mnemostroma.config import Config
from mnemostroma.integration import mcp_oauth_adapter
from mnemostroma.integration.tunnel import manager, state
from mnemostroma.memory import consolidation
from mnemostroma.storage.sqlite import DatabaseManager, init_db


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def test_pool_reports_failed_reconnect_and_keeps_the_call_error(caplog):
    pool = ipc_pool.IPCPool("/nonexistent.sock", size=1)
    conn = SimpleNamespace(
        call=AsyncMock(side_effect=ConnectionError("first")),
        close=AsyncMock(),
        connect=AsyncMock(side_effect=FileNotFoundError("gone")),
    )
    pool._started = True
    pool._pool.put_nowait(conn)

    with pytest.raises(ConnectionError, match="first"):
        await pool.call("t", {})

    assert any("reconnect failed" in m for m in _warnings(caplog))
    assert pool._pool.qsize() == 1


async def test_cancel_during_reconnect_is_not_swallowed():
    pool = ipc_pool.IPCPool("/nonexistent.sock", size=1)
    pool._started = True
    pool._pool.put_nowait(SimpleNamespace(
        call=AsyncMock(side_effect=ConnectionError()),
        close=AsyncMock(),
        connect=AsyncMock(side_effect=asyncio.CancelledError),
    ))

    with pytest.raises(asyncio.CancelledError):
        await pool.call("t", {})


async def test_corrupt_stored_data_is_reported_once_per_query(tmp_path, caplog):
    config = Config.load("config.json")
    conn = await init_db(tmp_path / "m.db", config=config)
    db = DatabaseManager(conn, config)
    try:
        for anchor_id in ("a1", "a2"):
            await db.db.execute(
                "INSERT INTO anchors (anchor_id, session_id, anchor_type, brief, key_facts, flags,"
                " decay_level, access_count, last_accessed_at, t_rel, created_at, updated_at,"
                " embedding) VALUES (?, 's', 't', 'b', '[]', '{}', 0, 0, 1, '{}', 1, 1, ?)",
                (anchor_id, b"odd"),
            )
        await db.db.execute(
            "INSERT INTO session_steps (session_id, msg_index, ts, importance, tags)"
            " VALUES ('s', 1, 1, 'low', 'not json')"
        )
        await db.db.commit()

        loaded = await db.load_anchors()
        assert [a.embedding for a in loaded] == [None, None]
        assert len([m for m in _warnings(caplog) if "Corrupt embedding in 2" in m]) == 1
        caplog.clear()
        assert (await db.get_anchor("a1")).embedding is None
        assert len(await db.find_anchors_by_flags()) == 2
        assert len([m for m in _warnings(caplog) if "Corrupt embedding" in m]) == 2
        assert (await db.load_session_steps("s"))[0]["tags"] == []
        assert any("Unreadable tags in 1 step" in m for m in _warnings(caplog))
        assert "not json" not in caplog.text
    finally:
        await conn.close()


def _adapter(wait):
    proc = MagicMock(pid=4242)
    proc.wait = wait
    return proc


async def test_adapter_that_cannot_be_killed_is_not_reported_stopped(caplog, capsys):
    proc = _adapter(AsyncMock(side_effect=asyncio.TimeoutError))
    proc.kill.side_effect = PermissionError("nope")

    await manager._shutdown(proc)

    assert "Stopped." not in capsys.readouterr().out
    assert any("Failed to kill" in m for m in _warnings(caplog))


async def test_adapter_already_gone_is_quiet(caplog):
    proc = _adapter(AsyncMock())
    proc.terminate.side_effect = ProcessLookupError

    assert await manager._stop_adapter(proc) is True
    assert _warnings(caplog) == []


def test_unreadable_url_file_is_reported_once(tmp_path, monkeypatch, caplog):
    (tmp_path / "user-a.txt").write_bytes(b"\xff\xfe\xff")
    monkeypatch.setattr(state, "_URLS_DIR", tmp_path)
    monkeypatch.setattr(state, "_unreadable_reported", set())

    assert state._read_canonical_url() is None
    assert state._read_canonical_url() is None

    assert len([m for m in _warnings(caplog) if "user-a.txt" in m]) == 1


async def test_tunnel_status_reports_broken_files(tmp_path, monkeypatch, caplog):
    home = tmp_path / ".mnemostroma"
    home.mkdir()
    (home / "tunnel_url").write_bytes(b"\xff\xfe\xff")
    (home / "serveo_tunnel.pid").write_text("junk")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    body = json.loads((await mcp_oauth_adapter.tunnel_status(MagicMock())).body)

    assert body["active"] is False
    messages = " ".join(_warnings(caplog))
    assert "tunnel_url" in messages and "serveo_tunnel.pid" in messages


def test_unreadable_adapter_state_is_logged_not_fatal(monkeypatch, caplog):
    import builtins

    import psutil

    cmd = ["python3", "-m", "mnemostroma.integration.mcp_stdio_adapter"]
    monkeypatch.setattr(psutil, "process_iter",
                        lambda attrs=None: [SimpleNamespace(pid=77, info={"cmdline": cmd}, environ=dict)])
    real_open = builtins.open

    def fake_open(path, *a, **kw):
        if str(path) == "/proc/77/stat":
            raise PermissionError("hidden")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", fake_open)
    with caplog.at_level(logging.DEBUG, logger="mnemostroma.watchdog"):
        watchdog._check_stale_adapters(10)

    assert "cannot read state of PID 77" in caplog.text


def test_lint_stays_clean():
    """The handlers fixed here must not turn back into bare pass/continue."""
    import shutil
    import subprocess
    import sys

    ruff = shutil.which("ruff") or str(Path(sys.executable).with_name("ruff"))
    if not Path(ruff).exists():
        pytest.skip("ruff is not installed")
    src = Path(consolidation.__file__).parents[1]
    files = [
        "ipc_pool.py", "ipc_server.py", "storage/sqlite.py", "memory/consolidation.py",
        "watchdog.py", "integration/tunnel/manager.py", "integration/tunnel/state.py",
        "integration/mcp_oauth_adapter.py",
    ]
    res = subprocess.run(
        [ruff, "check", "--no-cache", "--select", "S110,S112", *(str(src / f) for f in files)],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stdout
