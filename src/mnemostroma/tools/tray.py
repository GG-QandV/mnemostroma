# SPDX-License-Identifier: FSL-1.1-MIT
"""mnemostroma tray — AppIndicator system tray (Linux native).

Memory layer indicator for Mnemostroma.

Colours and labels: see tray_status.py.
"""
import shlex
import subprocess
import threading
import time
from pathlib import Path

from mnemostroma.tools.tray_status import COLOURS as _COLOURS
from mnemostroma.tools.tray_status import LABELS as _LABELS
from mnemostroma.tools.tray_status import ST_IDLE as _ST_IDLE
from mnemostroma.tools.tray_status import detect_status as _detect_status
from mnemostroma.tools.tray_status import tray_lock

try:
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('AppIndicator3', '0.1')
    from gi.repository import AppIndicator3 as appindicator
    from gi.repository import GLib, Gtk
    HAS_APPINDICATOR = True
except (ImportError, ValueError):
    HAS_APPINDICATOR = False

_SIZE = 64
_POLL_SEC = 1.0
_ICON_DIR = Path.home() / ".local/share/mnemostroma/icons"


def _hex_to_rgb(hex_color: str) -> tuple:
    """Convert hex color to RGB tuple (0-1 range)."""
    hex_color = hex_color.lstrip('#')
    return tuple(int(hex_color[i:i+2], 16) / 255.0 for i in (0, 2, 4))


def _make_memory_icon(color: str) -> str:
    """Create SVG icon: stacked memory layers (3 blocks stacked)."""
    r, g, b = _hex_to_rgb(color)
    rgb_str = f"{int(r*255)},{int(g*255)},{int(b*255)}"

    # Three stacked blocks (memory layers)
    svg = f"""<?xml version="1.0" encoding="UTF-8"?>
<svg width="{_SIZE}" height="{_SIZE}" xmlns="http://www.w3.org/2000/svg">
  <!-- Background -->
  <rect width="{_SIZE}" height="{_SIZE}" fill="transparent"/>

  <!-- Memory layer 3 (bottom) -->
  <rect x="12" y="44" width="40" height="12" fill="rgb({rgb_str})" opacity="0.5" rx="2"/>

  <!-- Memory layer 2 (middle) -->
  <rect x="10" y="28" width="44" height="14" fill="rgb({rgb_str})" opacity="0.75" rx="2"/>

  <!-- Memory layer 1 (top) -->
  <rect x="8" y="10" width="48" height="16" fill="rgb({rgb_str})" rx="2"/>

  <!-- Highlight on top layer -->
  <rect x="10" y="12" width="8" height="4" fill="white" opacity="0.4" rx="1"/>
</svg>"""
    return svg


class DaemonTrayApp:
    """AppIndicator system tray for Mnemostroma (Linux)."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.indicator = None
        self.item_status = None
        self.current_status = _ST_IDLE
        self.running = True
        self._init_indicator()

    def _open_watch(self, widget=None):
        """Open 'mnemostroma watch' in terminal."""
        try:
            from mnemostroma.integration.tunnel.resolve import resolve_mnemostroma_executable

            watch_cmd = shlex.join([*resolve_mnemostroma_executable(), "watch"]) + "; bash"
            terminals = [
                ["x-terminal-emulator", "-e", "bash", "-c", watch_cmd],
                ["gnome-terminal", "--", "bash", "-c", watch_cmd],
                ["konsole", "-e", "bash", "-c", watch_cmd],
                ["xterm", "-e", "bash", "-c", watch_cmd],
            ]
            for term_cmd in terminals:
                try:
                    subprocess.Popen(term_cmd)
                    return
                except FileNotFoundError:
                    continue
        except Exception as e:
            print(f"Error opening watch: {e}")

    def _run_action(self, question: str, action, done: str, failed: str) -> None:
        """Ask, run in the background, tell the result."""
        if self._dialog(question, Gtk.MessageType.QUESTION, Gtk.ButtonsType.YES_NO) != Gtk.ResponseType.YES:
            return

        def work():
            try:
                ok = action()
            except Exception as e:
                print(f"Tray action failed: {e}")
                ok = False
            GLib.idle_add(self._dialog, done if ok else failed,
                          Gtk.MessageType.INFO if ok else Gtk.MessageType.ERROR, Gtk.ButtonsType.CLOSE)

        threading.Thread(target=work, daemon=True).start()

    def _dialog(self, text: str, kind, buttons):
        dialog = Gtk.MessageDialog(message_type=kind, buttons=buttons, text=text)
        dialog.set_title("Mnemostroma")
        try:
            return dialog.run()
        finally:
            dialog.destroy()

    def _restart_daemon(self, widget=None):
        from mnemostroma.tools.cleanup import restart_daemon_services
        self._run_action("Restart the daemon? Memory is unavailable for about a minute.",
                         restart_daemon_services, "The daemon was restarted.",
                         "The daemon was not restarted. See 'mnemostroma status'.")

    def _apply_status(self, status: str):
        """Put the status on the icon, the panel label and the menu."""
        icon = f"mnemostroma-memory-{status}"
        try:
            _ICON_DIR.mkdir(parents=True, exist_ok=True)
            (_ICON_DIR / f"{icon}.svg").write_text(
                _make_memory_icon(_COLOURS[status]), encoding="utf-8"
            )
            self.indicator.set_icon_full(icon, _LABELS[status])
        except OSError as e:
            print(f"Failed to write tray icon: {e}")
        self.indicator.set_label(_LABELS[status], "")
        self.item_status.set_label(_LABELS[status])
        self.current_status = status

    def _update_status(self):
        """Poll the daemon status and update the indicator."""
        shown = self.current_status
        while self.running:
            status = _detect_status(self.db_path)
            if status != shown:
                shown = status
                # GTK may only be touched from the main loop
                GLib.idle_add(self._apply_status, status)
            time.sleep(_POLL_SEC)

    def _clean_zombies(self, widget=None):
        from mnemostroma.tools.cleanup import run_emergency_cleanup
        self._run_action("Stop all Mnemostroma processes and start them again?",
                         run_emergency_cleanup, "All services were restarted.",
                         "Not everything was restarted. Run 'mnemostroma on'.")

    def _init_indicator(self):
        """Initialize AppIndicator."""
        self.indicator = appindicator.Indicator.new(
            "mnemostroma-memory",
            "mnemostroma-memory-idle",
            appindicator.IndicatorCategory.APPLICATION_STATUS
        )
        self.indicator.set_icon_theme_path(str(_ICON_DIR))
        self.indicator.set_status(appindicator.IndicatorStatus.ACTIVE)

        # Create menu
        menu = Gtk.Menu()

        # The label itself shows the status
        self.item_status = Gtk.MenuItem(label="Status")
        self.item_status.set_sensitive(False)
        menu.append(self.item_status)

        item_watch = Gtk.MenuItem(label="Open Watch")
        item_watch.connect("activate", self._open_watch)
        menu.append(item_watch)

        item_restart = Gtk.MenuItem(label="Restart Daemon")
        item_restart.connect("activate", self._restart_daemon)
        menu.append(item_restart)

        item_clean = Gtk.MenuItem(label="Hard RAM Reset (Emergency)")
        item_clean.connect("activate", self._clean_zombies)
        menu.append(item_clean)

        menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="Quit")
        item_quit.connect("activate", self._quit)
        menu.append(item_quit)

        menu.show_all()
        self.indicator.set_menu(menu)

        # Initial status
        self._apply_status(_detect_status(self.db_path))

        # Start polling thread
        t = threading.Thread(target=self._update_status, daemon=True)
        t.start()

    def _quit(self, widget=None):
        """Quit application."""
        self.running = False
        Gtk.main_quit()

    def run(self):
        """Run the tray application."""
        Gtk.main()


def _run_gtk(db_path: Path, interval: int) -> None:
    if not HAS_APPINDICATOR:
        raise ImportError("AppIndicator3 is not available")
    DaemonTrayApp(db_path).run()


def _run_pyqt(db_path: Path, interval: int) -> None:
    from .tray_pyqt import run_tray as run
    run(db_path, interval)


def _run_pystray(db_path: Path, interval: int) -> None:
    from .tray_old_pystray import run_tray as run
    run(db_path, interval)


def run_tray(db_path: Path, interval: int = 3):
    """Start the system tray icon. Blocks until user quits.

    PyQt6 first: only it has the tunnel menu, and the systemd unit runs it as well.
    """
    lock = tray_lock()
    if lock.holder() is not None:
        print("The tray is already running.")
        return
    for name, run in (("PyQt6", _run_pyqt), ("AppIndicator3", _run_gtk), ("pystray", _run_pystray)):
        try:
            if name != "PyQt6" and not lock.acquire():  # the PyQt6 tray takes it itself
                print("The tray is already running.")
                return
            run(db_path, interval)
            return
        except Exception as e:
            print(f"{name} tray is not available: {e}")

    raise ImportError("No tray implementation available (tried PyQt6, AppIndicator3, pystray). "
                      "Run: pip install 'mnemostroma[tray]'")
