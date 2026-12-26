# SPDX-License-Identifier: FSL-1.1-MIT
"""mnemostroma tray — system tray status indicator.

Floating coloured circle in the OS taskbar/tray that reflects
the live health of the Mnemostroma daemon.

Colours and labels: see tray_status.py.

Install extras: pip install mnemostroma[tray]
Usage:          mnemostroma tray [--db logs.db] [--interval 3]
"""
import threading
import time
from pathlib import Path

from mnemostroma.tools.tray_status import COLOURS as _COLOURS
from mnemostroma.tools.tray_status import LABELS as _LABELS
from mnemostroma.tools.tray_status import ST_IDLE as _ST_IDLE
from mnemostroma.tools.tray_status import detect_status as _detect_status

_SIZE = 64   # icon canvas size in px
_R    = 28   # circle radius


def _make_icon(status: str):
    """Draw a coloured circle with a subtle shadow using Pillow."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (_SIZE, _SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx, cy = _SIZE // 2, _SIZE // 2
    colour = _COLOURS.get(status, _COLOURS[_ST_IDLE])
    rgb = tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))

    # Shadow
    shadow_offset = 2
    draw.ellipse(
        [cx - _R + shadow_offset, cy - _R + shadow_offset,
         cx + _R + shadow_offset, cy + _R + shadow_offset],
        fill=(0, 0, 0, 60)
    )
    # Main circle
    draw.ellipse(
        [cx - _R, cy - _R, cx + _R, cy + _R],
        fill=(*rgb, 255)
    )
    # Highlight — small white shimmer top-left
    hw = _R // 3
    draw.ellipse(
        [cx - _R + 6, cy - _R + 6,
         cx - _R + 6 + hw, cy - _R + 6 + hw],
        fill=(255, 255, 255, 90)
    )
    return img


# ── Tray runner ─────────────────────────────────────────────────

def run_tray(db_path: Path, interval: int = 3):
    """Start the system tray icon. Blocks until user quits."""
    try:
        import pystray
        from PIL import Image, ImageDraw  # noqa: F401 — verify pillow available
    except ImportError as e:
        missing = "pystray" if "pystray" in str(e) else "Pillow"
        raise ImportError(f"{missing} not installed. Run: pip install 'mnemostroma[tray]'")

    current_status = [_ST_IDLE]
    icon_ref = [None]

    def _poll():
        """Background thread: poll DB and update icon."""
        while True:
            status = _detect_status(db_path)
            if status != current_status[0]:
                current_status[0] = status
                if icon_ref[0]:
                    icon_ref[0].icon  = _make_icon(status)
                    icon_ref[0].title = _LABELS[status]
            time.sleep(interval)

    def _on_quit(icon, item):
        icon.stop()

    def _notify(icon, text):
        try:
            icon.notify(text, "Mnemostroma")
        except (NotImplementedError, RuntimeError, OSError, AttributeError) as e:
            print(f"Notification failed: {e}: {text}")  # not supported on all platforms

    def _on_status(icon, item):
        _notify(icon, _LABELS[current_status[0]])

    def _in_background(icon, action, done, failed):
        def work():
            try:
                ok = action()
            except Exception as e:
                print(f"Tray action failed: {e}")
                ok = False
            _notify(icon, done if ok else failed)

        threading.Thread(target=work, daemon=True).start()

    def _restart_daemon(icon, item):
        from mnemostroma.tools.cleanup import restart_daemon_services
        _in_background(icon, restart_daemon_services, "The daemon was restarted.",
                       "The daemon was not restarted. See 'mnemostroma status'.")

    def _clean_zombies(icon, item):
        from mnemostroma.tools.cleanup import run_emergency_cleanup
        _in_background(icon, run_emergency_cleanup, "All services were restarted.",
                       "Not everything was restarted. Run 'mnemostroma on'.")

    # pystray has no dialogs: a second click in a submenu is the confirmation
    def _confirmed(title, handler):
        return pystray.MenuItem(title, pystray.Menu(pystray.MenuItem("Yes, do it", handler)))

    menu = pystray.Menu(
        pystray.MenuItem("Status", _on_status),
        _confirmed("Restart Daemon", _restart_daemon),
        _confirmed("Hard RAM Reset (Emergency)", _clean_zombies),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _on_quit),
    )

    initial_status = _detect_status(db_path)
    current_status[0] = initial_status

    icon = pystray.Icon(
        name="mnemostroma",
        icon=_make_icon(initial_status),
        title=_LABELS[initial_status],
        menu=menu,
    )
    icon_ref[0] = icon

    # Start polling thread
    t = threading.Thread(target=_poll, daemon=True)
    t.start()

    icon.run()
