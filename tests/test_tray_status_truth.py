"""The tray must not call a stopped daemon ready, and must show what it computes."""
import json
import socket
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mnemostroma.tools import tray, tray_old_pystray, tray_status


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    data = tmp_path / ".mnemostroma"
    data.mkdir()
    return data


@pytest.fixture
def daemon(home):
    """A socket that answers like the daemon; set ``reply`` or leave None to stay silent."""
    state = {"reply": {"idle_sec": None, "errors": 0, "warnings": 0}, "asked": []}

    def serve(server):
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as reader:
                line = reader.readline()
                if line and state["reply"] is not None:
                    state["asked"].append(json.loads(line)["tool"])
                    conn.sendall(json.dumps({"id": 1, "result": state["reply"]}).encode() + b"\n")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(home / "daemon.sock"))
        server.listen()
        threading.Thread(target=serve, args=(server,), daemon=True).start()
        yield state


def _detectors():
    modules = [tray, tray_old_pystray]
    try:
        from mnemostroma.tools import tray_pyqt
        modules.append(tray_pyqt)
    except ImportError:
        pass
    return [m._detect_status for m in modules]


def test_stopped_daemon_is_offline(home):
    (home / "daemon.pid").write_text("999999999")
    assert {detect(home / "logs.db") for detect in _detectors()} == {"offline"}


def test_foreign_pid_is_not_the_daemon(home):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.8)"])
    try:
        (home / "daemon.pid").write_text(str(other.pid))
        assert tray_status.detect_status() == "offline"
    finally:
        other.kill()
        other.wait()


@pytest.mark.parametrize(("reply", "status"), [
    ({"idle_sec": 1, "errors": 0, "warnings": 0}, "processing"),
    ({"idle_sec": 5, "errors": 0, "warnings": 0}, "connected"),
    ({"idle_sec": 30, "errors": 0, "warnings": 0}, "idle"),
    ({"idle_sec": None, "errors": 0, "warnings": 0}, "idle"),
    ({"idle_sec": 1, "errors": 0, "warnings": 1}, "warning"),
    ({"idle_sec": 1, "errors": 1, "warnings": 1}, "error"),
])
def test_status_comes_from_the_daemon(daemon, reply, status):
    daemon["reply"] = reply
    assert tray_status.detect_status() == status
    assert daemon["asked"] == ["daemon_status"]


def test_broken_log_database_does_not_matter(home, daemon):
    (home / "logs.db").write_text("not a database")
    assert tray_status.detect_status(home / "logs.db") == "idle"


def test_daemon_without_an_answer_is_alive(daemon, monkeypatch):
    monkeypatch.setattr(tray_status, "_REPLY_TIMEOUT_SEC", 0.1)
    daemon["reply"] = None
    assert tray_status.detect_status() == "idle"


def test_verified_pid_means_alive(home, monkeypatch):
    proc = MagicMock()
    proc.cmdline.return_value = ["python3", "-m", "mnemostroma", "run"]
    monkeypatch.setattr(tray_status.psutil, "Process", lambda pid: proc)
    (home / "daemon.pid").write_text("123")
    assert tray_status.detect_status() == "idle"


def test_every_status_has_a_label_and_its_own_colour():
    assert tray_status.LABELS.keys() == tray_status.COLOURS.keys()
    assert len(set(tray_status.COLOURS.values())) == len(tray_status.COLOURS)


def test_gtk_tray_writes_icon_and_menu_label(tmp_path, monkeypatch):
    for name in ("appindicator", "Gtk", "GLib"):
        monkeypatch.setattr(tray, name, MagicMock(), raising=False)
    monkeypatch.setattr(tray.threading, "Thread", MagicMock())
    monkeypatch.setattr(tray, "_ICON_DIR", tmp_path / "icons")
    monkeypatch.setattr(tray, "_detect_status", lambda db: "offline")
    app = tray.DaemonTrayApp(Path("logs.db"))

    icon = tmp_path / "icons" / "mnemostroma-memory-offline.svg"
    assert "rgb(229,57,53)" in icon.read_text()
    app.indicator.set_icon_full.assert_called_with("mnemostroma-memory-offline", tray._LABELS["offline"])
    app.item_status.set_label.assert_called_with(tray._LABELS["offline"])

    # a change seen by the poller is applied through the GTK main loop
    monkeypatch.setattr(tray, "_detect_status", lambda db: "idle")
    monkeypatch.setattr(tray.time, "sleep", lambda s: setattr(app, "running", False))
    tray.GLib.idle_add.side_effect = lambda func, *args: func(*args)
    app._update_status()
    app.indicator.set_icon_full.assert_called_with("mnemostroma-memory-idle", tray._LABELS["idle"])
    assert (tmp_path / "icons" / "mnemostroma-memory-idle.svg").exists()
