"""The tray with the real Qt, offscreen, in its own process (other tests replace PyQt6)."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"


def _run(tmp_path, body):
    (tmp_path / ".mnemostroma").mkdir(exist_ok=True)
    code = textwrap.dedent("""
        import sys, threading
        from pathlib import Path
        from PyQt6.QtCore import QTimer
        from mnemostroma.integration.tunnel.state import TunnelSnapshot, TunnelState
        from mnemostroma.tools import tray_pyqt as tray
        OFF = TunnelSnapshot(TunnelState.DEAD, None, None)
        tray._detect_status = lambda db: "idle"
        tray.read_snapshot = lambda: OFF
        def make():
            return tray.DaemonTrayApp(["tray"], Path("logs.db"))
    """) + textwrap.dedent(body)
    env = dict(os.environ, HOME=str(tmp_path), QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(SRC))
    res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    if "No module named 'PyQt6'" in res.stderr:
        pytest.skip("PyQt6 is not installed")
    return res


def test_survives_a_failing_check_and_a_failing_update(tmp_path):
    res = _run(tmp_path, """
        app = make()
        def boom(*a): raise PermissionError("x")
        def step2():
            tray.read_snapshot = lambda: OFF
            app._show_state = boom
            app._check_status()
        tray.read_snapshot = boom
        app._check_status()
        QTimer.singleShot(200, step2)
        QTimer.singleShot(500, lambda: (print("alive"), app.quit()))
        app.exec()
    """)
    assert res.returncode == 0, res.stderr
    assert "alive" in res.stdout


def test_messages_are_shown_in_the_main_thread(tmp_path):
    res = _run(tmp_path, """
        app = make()
        app.tray_icon.showMessage = lambda *a: print(
            a[0], a[1], threading.current_thread() is threading.main_thread())
        def fail(): raise RuntimeError("x")
        app._in_background("Good", lambda: True, "done", "failed")
        app._in_background("Bad", fail, "done", "failed")
        QTimer.singleShot(300, app.quit)
        app.exec()
    """)
    assert sorted(res.stdout.splitlines()) == ["Bad failed True", "Good done True"], res.stderr


def test_slow_daemon_does_not_block_the_menu(tmp_path):
    res = _run(tmp_path, """
        import time
        calls = []
        def slow(db):
            calls.append(1); time.sleep(0.5); return "offline"
        tray._detect_status = slow
        start = time.monotonic()
        app = make()
        app._check_status()
        print("blocked" if time.monotonic() - start > 0.4 else "free", len(calls))
        QTimer.singleShot(900, lambda: (print(app.current_status), app.quit()))
        app.exec()
    """)
    assert res.stdout.split() == ["free", "1", "offline"], res.stderr


def test_second_tray_leaves_at_once(tmp_path):
    res = _run(tmp_path, """
        import subprocess
        lock = tray.tray_lock()
        assert lock.acquire()
        child = "from pathlib import Path; from mnemostroma.tools.{} import run_tray; run_tray(Path('x'))"
        for module in ("tray_pyqt", "tray"):
            r = subprocess.run([sys.executable, "-c", child.format(module)], capture_output=True, text=True, timeout=10)
            print(r.returncode, r.stdout.strip())
    """)
    assert res.stdout.splitlines() == ["0 The tray is already running."] * 2, res.stderr


def test_stuck_tunnel_is_not_called_starting(tmp_path):
    res = _run(tmp_path, """
        import time
        app = make()
        stale = TunnelSnapshot(TunnelState.STALE, None, 1)
        tray.read_snapshot = lambda: stale
        for since in (time.monotonic(), time.monotonic() - 61):
            app._stale_since = since
            app._populate_tunnel_submenu()
            print(app._tunnel_submenu.actions()[0].text())
    """)
    assert res.stdout.splitlines() == ["Tunnel: Starting…", "Tunnel: Not responding, try Restart"], res.stderr
