# SPDX-License-Identifier: FSL-1.1-MIT
"""mnemostroma tray — PyQt6 system tray with working menu.

Floating coloured circle in the OS taskbar/tray that reflects
the live health of the Mnemostroma daemon.

Colours and labels: see tray_status.py.
"""
import contextlib
import logging
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QSize, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from mnemostroma.integration.tunnel.state import (
    TunnelState,
    force_kill_tunnel,
    get_tunnel_token,
    get_tunnel_url,
    kill_orphan_tunnel_processes,
    read_snapshot,
)
from mnemostroma.integration.tunnel.ui_meta import chat_routes, get_meta
from mnemostroma.tools.tray_status import COLOURS as _COLOURS
from mnemostroma.tools.tray_status import LABELS as _LABELS
from mnemostroma.tools.tray_status import ST_IDLE as _ST_IDLE
from mnemostroma.tools.tray_status import detect_status as _detect_status
from mnemostroma.tools.tray_status import tray_lock

logger = logging.getLogger("mnemostroma.tray")


OAUTH_PORT = 8769
_ADAPTER_READY_TIMEOUT = 8.0
_ADAPTER_POLL_INTERVAL = 0.5
_CLI_TIMEOUT = 120


_children: list[subprocess.Popen] = []


def _copy(text: str) -> None:
    try:
        QApplication.clipboard().setText(text)
    except Exception as e:
        logger.warning("clipboard copy failed: %s", e)


def _reap_children() -> None:
    """Убрать завершившихся детей, иначе они остаются зомби (Popen без wait)."""
    _children[:] = [p for p in _children if p.poll() is None]


def _run_cli(*args: str) -> bool:
    """Run ``mnemostroma ...`` to the end; the tunnel it starts detaches itself."""
    from mnemostroma.integration.tunnel.resolve import resolve_mnemostroma_executable
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        res = subprocess.run(resolve_mnemostroma_executable() + list(args), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             timeout=_CLI_TIMEOUT, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("mnemostroma %s: %s", " ".join(args), e)
        return False
    return res.returncode == 0


def _terminal_commands(cmd: str) -> list[list[str]]:
    """Ways to run ``cmd`` in a terminal window that stays open, best first."""
    if sys.platform == "win32":
        return [["cmd", "/c", "start", "Mnemostroma", "cmd", "/k",
                 sys.executable, "-m", "mnemostroma", "watch"]]
    if sys.platform == "darwin":
        return [["osascript", "-e", f'tell application "Terminal" to do script "{cmd}"']]
    keep = f"{cmd}; exec bash"
    return [
        ["x-terminal-emulator", "-e", "bash", "-c", keep],
        ["gnome-terminal", "--", "bash", "-c", keep],
        ["tilix", "-e", f"bash -c {shlex.quote(keep)}"],
        ["konsole", "-e", "bash", "-c", keep],
        ["xfce4-terminal", "-x", "bash", "-c", keep],
        ["xterm", "-e", "bash", "-c", keep],
    ]


def _wait_for_adapter(port: int, timeout: float = _ADAPTER_READY_TIMEOUT) -> bool:
    """Ждёт пока OAuth adapter начнёт отвечать 200 на /health."""
    import urllib.request
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # Adapter not ready yet is expected while polling; caller reports final timeout.
        with contextlib.suppress(OSError, ValueError):
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health",
                timeout=1.0
            ) as r:
                if r.status == 200:
                    return True
        time.sleep(_ADAPTER_POLL_INTERVAL)
    return False


class TunnelUrlWatcher:
    """
    Следит за изменением tunnel_url. Интегрируется в существующий QTimer (_check_status).
    При появлении нового URL показывает balloon-уведомление через tray_icon.
    """

    def __init__(self, tray_icon: QSystemTrayIcon) -> None:
        self._tray     = tray_icon
        self._last_url = get_tunnel_url()

    def check(self) -> None:
        current = get_tunnel_url()
        if current and current != self._last_url:
            self._last_url = current
            self._notify(current)
        elif not current and self._last_url is not None:
            self._last_url = None

    def _notify(self, url: str) -> None:
        short = url.replace("https://", "")[:50]
        self._tray.showMessage(
            "🌐 Tunnel Ready",
            f"Open Tray → Tunnel to copy per-chat URLs\n{short}",
            QSystemTrayIcon.MessageIcon.Information,
            6000,
        )

_SIZE = 64   # icon canvas size in px
_R = 28      # circle radius
_STUCK_AFTER_SEC = 60


def _make_icon(status: str) -> QIcon:
    """Draw a coloured circle with shadow using QPainter."""
    pixmap = QPixmap(QSize(_SIZE, _SIZE))
    pixmap.fill(QColor("transparent"))

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    cx, cy = _SIZE // 2, _SIZE // 2
    color_hex = _COLOURS.get(status, _COLOURS[_ST_IDLE])

    # Shadow
    shadow_color = QColor(0, 0, 0, 60)
    painter.setBrush(shadow_color)
    painter.setPen(QColor("transparent"))
    painter.drawEllipse(cx - _R + 2, cy - _R + 2, _R * 2, _R * 2)

    # Main circle
    main_color = QColor(color_hex)
    painter.setBrush(main_color)
    painter.drawEllipse(cx - _R, cy - _R, _R * 2, _R * 2)

    # Highlight
    highlight_color = QColor(255, 255, 255, 90)
    painter.setBrush(highlight_color)
    hw = _R // 3
    painter.drawEllipse(cx - _R + 6, cy - _R + 6, hw, hw)

    painter.end()
    return QIcon(pixmap)


class DaemonTrayApp(QApplication):
    """PyQt6 system tray application for Mnemostroma."""

    # Qt widgets belong to the main thread; workers only send these.
    status_ready = pyqtSignal(object, object)
    message = pyqtSignal(str, str, bool)

    def __init__(self, sys_argv, db_path: Path):
        super().__init__(sys_argv)
        self.setQuitOnLastWindowClosed(False)  # closing a question is not closing the tray
        self.db_path = db_path
        self.tray_icon = None
        self.current_status = None
        self.timer = None
        self._polling = False
        self._stale_since = None
        self._tunnel_watcher = None
        self.status_ready.connect(self._apply_status)
        self.message.connect(self._show_message)
        self._init_tray()
        self._tunnel_watcher = TunnelUrlWatcher(self.tray_icon)

    def _create_icon(self, status: str) -> QIcon:
        """Create icon for current status."""
        return _make_icon(status)

    def _check_status(self):
        """Ask for the state in a thread: a busy daemon must not freeze the menu."""
        _reap_children()
        if self._polling:
            return
        self._polling = True
        threading.Thread(target=self._poll_once, daemon=True).start()

    def _poll_once(self):
        try:
            self.status_ready.emit(_detect_status(self.db_path), read_snapshot())
        except Exception as e:
            logger.warning("status check failed: %s", e)
        finally:
            self._polling = False

    def _apply_status(self, status, snap):
        # An exception in a slot would end the process
        try:
            self._show_state(status, snap)
        except Exception as e:
            logger.warning("tray update failed: %s", e)

    def _show_state(self, status, snap):
        if status != self.current_status:
            self.current_status = status
            self.tray_icon.setIcon(self._create_icon(status))

        if snap.state == TunnelState.STALE:
            self._stale_since = self._stale_since or time.monotonic()
        else:
            self._stale_since = None

        tooltip = f"{_LABELS[status]}\nTunnel: {snap.state.value.upper()}"
        if snap.url:
            tooltip += f"\n{snap.url}"
        MAX_TOOLTIP_WIN = 127
        if sys.platform == "win32" and len(tooltip) > MAX_TOOLTIP_WIN:
            tooltip = tooltip[:MAX_TOOLTIP_WIN - 1] + "…"
        self.tray_icon.setToolTip(tooltip)

        if self._tunnel_watcher:
            self._tunnel_watcher.check()

    def _show_message(self, title: str, text: str, ok: bool) -> None:
        icon = QSystemTrayIcon.MessageIcon
        self.tray_icon.showMessage(title, text, icon.Information if ok else icon.Warning, 5000)

    def _confirm(self, question: str) -> bool:
        buttons = QMessageBox.StandardButton
        return QMessageBox.question(None, "Mnemostroma", question, buttons.Yes | buttons.No,
                                    buttons.No) == buttons.Yes

    def _in_background(self, title: str, action, done: str, failed: str) -> None:
        """Run ``action() -> bool`` in a thread and tell the result."""
        def work():
            try:
                ok = action()
            except Exception as e:
                logger.warning("%s failed: %s", title, e)
                ok = False
            self.message.emit(title, done if ok else failed, ok)

        threading.Thread(target=work, daemon=True).start()

    def _open_watch(self):
        """Open 'mnemostroma watch' in new terminal."""
        cmd = f"{shlex.quote(sys.executable)} -m mnemostroma watch"
        for term_cmd in _terminal_commands(cmd):
            try:
                _children.append(subprocess.Popen(term_cmd))
                return
            except OSError:
                continue
        self._show_message("Open Watch", f"No terminal found. Run: {cmd}", False)

    def _restart_daemon(self):
        from mnemostroma.tools.cleanup import restart_daemon_services
        if self._confirm("Restart the daemon? Memory is unavailable for about a minute."):
            self._in_background("Restart Daemon", restart_daemon_services, "The daemon was restarted.",
                                "The daemon was not restarted. See 'mnemostroma status'.")

    def _show_status(self):
        """Show status in tray balloon."""
        status = self.current_status or _ST_IDLE
        self._show_message("Mnemostroma Status", _LABELS[status], True)

    def _clean_zombies(self):
        """Hard reset memory and zombies via integrated cleanup module."""
        from mnemostroma.tools.cleanup import run_emergency_cleanup
        if self._confirm("Stop all Mnemostroma processes and start them again?"):
            self._in_background("Hard RAM Reset", run_emergency_cleanup, "All services were restarted.",
                                "Not everything was restarted. Run 'mnemostroma on'.")

    def _populate_tunnel_submenu(self) -> None:
        """Пересобирает tunnel submenu при каждом открытии (aboutToShow — нет кэша)."""
        self._tunnel_submenu.clear()

        snap = read_snapshot()
        s = snap.state
        url = snap.url
        token = get_tunnel_token()

        # --- Строка статуса (не кликабельна, только инфо) ---
        if s == TunnelState.ACTIVE:
            label = "Tunnel: ACTIVE"
            if url:
                short = url.replace("https://", "").replace("http://", "")[:35]
                label += f" ({short})"
        elif s == TunnelState.STALE:
            stale_since = getattr(self, "_stale_since", None)
            stuck = stale_since is not None and time.monotonic() - stale_since > _STUCK_AFTER_SEC
            label = "Tunnel: Not responding, try Restart" if stuck else "Tunnel: Starting…"
            if url:
                short = url.replace("https://", "").replace("http://", "")[:35]
                label += f" ({short})"
        else:
            label = "Tunnel: Off"

        status_action = self._tunnel_submenu.addAction(label)
        status_action.setEnabled(False)
        self._tunnel_submenu.addSeparator()

        # --- Per-chat submenu (показываем всегда, когда есть URL: ACTIVE или
        # STALE-с-каноникалом — туннель может работать без отслеженного PID,
        # например через системный cloudflared) ---
        if url:
            try:
                from mnemostroma.integration.mcp_oauth_adapter import load_route_config
                routes = load_route_config().routes
            except Exception as e:
                logger.warning("tray tunnel menu: failed to load routes.json: %s", e)
                routes = {}

            for path, route_cfg in chat_routes(routes):
                meta      = get_meta(route_cfg["client"])
                full_url  = f"{url}{path}"
                auth_list = route_cfg.get("auth", [])
                show_tok  = meta["needs_token"] and "bearer" in auth_list and token is not None

                sub = self._tunnel_submenu.addMenu(f"{meta['icon']} {meta['label']}")

                act_url = sub.addAction("📋 Copy URL")
                act_url.triggered.connect(lambda checked, v=full_url: _copy(v))

                if show_tok:
                    act_tok = sub.addAction("📋 Copy Token")
                    act_tok.triggered.connect(lambda checked, t=token: _copy(t))

                hint_action = sub.addAction(meta["hint"])
                hint_action.setEnabled(False)

            self._tunnel_submenu.addSeparator()

        # --- Кнопки управления ---
        start = self._tunnel_submenu.addAction("▶  Start Tunnel")
        start.setEnabled(s == TunnelState.DEAD)
        start.triggered.connect(self._on_tunnel_start)

        stop = self._tunnel_submenu.addAction("■  Stop Tunnel")
        stop.setEnabled(s in (TunnelState.ACTIVE, TunnelState.STALE))
        stop.triggered.connect(self._on_tunnel_stop)

        restart = self._tunnel_submenu.addAction("↺  Restart Tunnel")
        restart.setEnabled(True)
        restart.triggered.connect(self._on_tunnel_restart)

        self._tunnel_submenu.addSeparator()

        kill = self._tunnel_submenu.addAction("✕  Force Kill Tunnel (Emergency)")
        kill.setEnabled(True)
        kill.triggered.connect(self._on_tunnel_force_kill)

    def _on_tunnel_start(self) -> None:
        def start() -> bool:
            return _run_cli("tunnel", "start", "--background") and _wait_for_adapter(OAUTH_PORT)

        self._in_background("Tunnel Start", start, "The tunnel is starting.",
                            "The tunnel did not start. Run 'mnemostroma tunnel status' for details.")

    def _on_tunnel_stop(self) -> None:
        self._in_background("Tunnel Stop", lambda: _run_cli("tunnel", "stop"), "The tunnel is stopped.",
                            "The tunnel may still be running, see 'mnemostroma tunnel status'.")

    def _on_tunnel_restart(self) -> None:
        """Through the CLI: killing only the adapter makes its manager bring it back."""
        self._in_background("Tunnel Restart", lambda: _run_cli("tunnel", "restart"),
                            "The tunnel was restarted.",
                            "The tunnel was not restarted. Run 'mnemostroma tunnel status' for details.")

    def _on_tunnel_force_kill(self) -> None:
        if not self._confirm("Kill all processes of the tunnel?"):
            return

        def kill() -> bool:
            # systemd and the manager first: both would bring a killed adapter back.
            stopped = _run_cli("tunnel", "stop")
            force_kill_tunnel()
            if orphans := kill_orphan_tunnel_processes():
                logger.info("killed %d leftover tunnel process(es): %s", len(orphans), orphans)
            return stopped

        self._in_background("Tunnel Force Kill", kill, "The tunnel is stopped.",
                            "The tunnel may still be running, see 'mnemostroma tunnel status'.")

    def _init_tray(self):
        """Initialize system tray icon and menu."""
        # Create initial icon
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(self._create_icon(_ST_IDLE))
        self.tray_icon.setToolTip("Mnemostroma: initializing...")

        # Create menu
        menu = QMenu()
        menu.addAction("Status", self._show_status)
        menu.addAction("Open Watch", self._open_watch)
        menu.addAction("Restart Daemon", self._restart_daemon)
        menu.addAction("Hard RAM Reset (Emergency)", self._clean_zombies)
        menu.addSeparator()

        self._tunnel_submenu = QMenu("🌐 Tunnel")
        self._tunnel_submenu.aboutToShow.connect(self._populate_tunnel_submenu)
        menu.addMenu(self._tunnel_submenu)

        menu.addSeparator()
        menu.addAction("Quit", self.quit)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.show()

        # Start polling timer
        self.timer = QTimer()
        self.timer.timeout.connect(self._check_status)
        self.timer.start(3000)  # Poll every 3 seconds

        # Initial status check
        self._check_status()


def _ensure_display() -> None:
    """A unit started before the desktop gets no DISPLAY; use the X server that is there."""
    if not sys.platform.startswith("linux"):
        return
    if any(os.environ.get(v) for v in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")):
        return
    servers = sorted(Path("/tmp/.X11-unix").glob("X*"))
    if not servers:
        # systemd starts the unit again later; without this Qt aborts and dumps core
        sys.exit("No display yet: the desktop session is not ready.")
    os.environ["DISPLAY"] = f":{servers[0].name[1:]}"
    os.environ.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))


def run_tray(db_path: Path, interval: int = 3):
    """Start the system tray icon. Blocks until user quits."""
    lock = tray_lock()
    if not lock.acquire():
        print("The tray is already running.")
        return
    try:
        _ensure_display()
        app = DaemonTrayApp(sys.argv, db_path)
        code = app.exec()
    finally:
        lock.release()
    sys.exit(code)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    run_tray(Path.home() / ".mnemostroma" / "logs.db")
