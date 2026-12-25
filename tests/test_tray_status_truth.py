"""The tray must not call a stopped daemon ready, and must show what it computes."""
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mnemostroma.tools import tray, tray_old_pystray, tray_status


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".mnemostroma"
    data.mkdir()
    conn = sqlite3.connect(data / "logs.db")
    conn.execute("CREATE TABLE onnx_logs (ts INTEGER, level TEXT)")
    conn.execute("INSERT INTO onnx_logs VALUES (?, 'INFO')", (int(time.time() * 1000) - 3_600_000,))
    conn.commit()
    conn.close()
    return data


def _detectors():
    modules = [tray, tray_old_pystray]
    try:
        from mnemostroma.tools import tray_pyqt
        modules.append(tray_pyqt)
    except ImportError:
        pass
    return [m._detect_status for m in modules]


def test_stopped_daemon_with_old_rows_is_an_error(home):
    (home / "daemon.pid").write_text("999999999")
    assert {detect(home / "logs.db") for detect in _detectors()} == {"error"}


def test_foreign_pid_is_not_the_daemon(home):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.8)"])
    try:
        (home / "daemon.pid").write_text(str(other.pid))
        assert tray_status.detect_status(home / "logs.db") == "error"
    finally:
        other.kill()
        other.wait()


def test_listening_socket_means_alive(home):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(home / "daemon.sock"))
        server.listen()
        assert tray_status.detect_status(home / "logs.db") == "idle"


def test_verified_pid_means_alive(home, monkeypatch):
    proc = MagicMock()
    proc.cmdline.return_value = ["python3", "-m", "mnemostroma", "run"]
    monkeypatch.setattr(tray_status.psutil, "Process", lambda pid: proc)
    (home / "daemon.pid").write_text("123")
    assert tray_status.detect_status(home / "logs.db") == "idle"


def test_gtk_tray_writes_icon_and_menu_label(tmp_path, monkeypatch):
    for name in ("appindicator", "Gtk", "GLib"):
        monkeypatch.setattr(tray, name, MagicMock(), raising=False)
    monkeypatch.setattr(tray.threading, "Thread", MagicMock())
    monkeypatch.setattr(tray, "_ICON_DIR", tmp_path / "icons")
    monkeypatch.setattr(tray, "_detect_status", lambda db: "error")
    app = tray.DaemonTrayApp(Path("logs.db"))

    icon = tmp_path / "icons" / "mnemostroma-memory-error.svg"
    assert "rgb(229,57,53)" in icon.read_text()
    app.indicator.set_icon_full.assert_called_with("mnemostroma-memory-error", tray._LABELS["error"])
    app.item_status.set_label.assert_called_with(tray._LABELS["error"])

    # a change seen by the poller is applied through the GTK main loop
    monkeypatch.setattr(tray, "_detect_status", lambda db: "idle")
    monkeypatch.setattr(tray.time, "sleep", lambda s: setattr(app, "running", False))
    tray.GLib.idle_add.side_effect = lambda func, *args: func(*args)
    app._update_status()
    app.indicator.set_icon_full.assert_called_with("mnemostroma-memory-idle", tray._LABELS["idle"])
    assert (tmp_path / "icons" / "mnemostroma-memory-idle.svg").exists()
