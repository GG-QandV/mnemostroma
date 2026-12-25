"""Tests for tools/watch.py memory snapshot (stdlib-only, no new deps)."""
import os

from mnemostroma.tools.watch import _memory_snapshot, _proc_status, _read_budget


def test_snapshot_has_all_keys_live():
    m = _memory_snapshot()
    assert set(m) == {
        "procs", "rss_mb", "swap_mb", "daemon_pid",
        "anon_mb", "zswap_mb", "peak_mb", "cap_mb", "budget_mb",
    }
    assert isinstance(m["procs"], int) and m["procs"] >= 0
    assert m["rss_mb"] >= 0 and m["swap_mb"] >= 0
    assert m["budget_mb"] > 0


def test_proc_status_missing_returns_zeros(tmp_path):
    assert _proc_status("999999999", proc_root=str(tmp_path)) == (0, 0)


def test_snapshot_fake_proc_root(tmp_path):
    p = tmp_path / "1234"
    p.mkdir()
    (p / "cmdline").write_bytes(b"/venv/bin/python3\x00-m\x00mnemostroma\x00run\x00")
    (p / "status").write_text("VmRSS:\t   10240 kB\nVmSwap:\t    2048 kB\n")
    (p / "cgroup").write_text("0::/user.slice/app.slice/mnemostroma-daemon.service\n")
    # noise: a shell that merely mentions the path must NOT match
    q = tmp_path / "5678"
    q.mkdir()
    (q / "cmdline").write_bytes(b"/bin/bash\x00-c\x00cd /home/user/projects/mnemostroma\x00")
    (q / "status").write_text("VmRSS:\t   4096 kB\nVmSwap:\t       0 kB\n")
    (q / "cgroup").write_text("0::/user.slice/app.slice/session.scope\n")

    m = _memory_snapshot(proc_root=str(tmp_path))
    assert m["procs"] == 1
    assert m["rss_mb"] == 10.0
    assert m["swap_mb"] == 2.0
    assert m["daemon_pid"] == 1234
    # fake cgroup path does not exist under /sys/fs/cgroup → graceful None
    assert m["anon_mb"] is None
    assert m["zswap_mb"] is None


def test_snapshot_ignores_self_current_process():
    # current pytest process cmdline contains "mnemostroma" (test path) but
    # must be excluded via self-pid filtering or strict token match
    m = _memory_snapshot()
    me = str(os.getpid())
    assert m["daemon_pid"] is None or m["daemon_pid"] != int(me)


def test_read_budget_matches_live_config():
    import json
    from pathlib import Path
    cfg = Path.home() / ".mnemostroma" / "config.json"
    if cfg.exists():
        expected = float(json.loads(cfg.read_text()).get("resources", {}).get("ram_budget_mb", 1050.0))
        assert _read_budget() == expected


class _FakeScr:
    def __init__(self, h=24, w=120):
        self.h, self.w = h, w
        self.texts = []

    def getmaxyx(self):
        return (self.h, self.w)

    def erase(self):
        pass

    def refresh(self):
        pass

    def addstr(self, *args):
        # (y, x, s[, attr]) — record text only; colors tracked via _Pair.used
        s = args[2] if len(args) >= 3 else args[0]
        self.texts.append(s)


class _Pair(int):
    """Stub color: behaves like a curses attr int, records pair numbers used."""
    used: list = []

    def __new__(cls, n):
        obj = super().__new__(cls, 1000 + n)
        cls.used.append(n)
        return obj


def _draw_with_stub(logs, health):
    """Run WatchUI.draw with stubbed curses (no terminal needed)."""
    import mnemostroma.tools.watch as wmod
    from unittest.mock import patch
    import types
    _Pair.used.clear()
    stub = types.SimpleNamespace(
        A_DIM=1, A_BOLD=2, A_REVERSE=4,
        color_pair=lambda n: _Pair(n),
    )
    scr = _FakeScr()
    ui = wmod.WatchUI.__new__(wmod.WatchUI)
    ui.stdscr = scr
    with patch.object(wmod, "curses", stub):
        ui.draw(logs, health, wmod.Path.home(), 2, 30)
    return scr


def _log(component, **kw):
    row = {"ts": 0, "component": component, "event": "e", "data": {},
           "latency_ms": 0.0, "session_id": None, "level": "INFO"}
    row.update(kw)
    return row


def test_draw_hides_empty_sections():
    logs = [_log("tools.active"), _log("storage.flush")]
    scr = _draw_with_stub(logs, None)
    blob = "\n".join(scr.texts)
    assert "OBSERVER" not in blob
    assert "SEARCH & MEMORY" not in blob
    assert "MEM:" in blob  # memory section always renders
    assert "HISTORIC" not in blob
    assert "LIVE" not in blob


def test_draw_shows_observer_section_when_rows_exist():
    logs = [_log("observer.filter", data={"importance": "high"}),
            _log("matrix.search", latency_ms=10.0),
            _log("tools.active")]
    scr = _draw_with_stub(logs, None)
    blob = "\n".join(scr.texts)
    assert "OBSERVER" in blob
    assert "filter:" in blob
    assert "SEARCH & MEMORY" in blob
    assert "search:" in blob


def test_draw_title_is_watch_memory_and_active():
    scr = _draw_with_stub([_log("tools.active")], None)
    blob = "\n".join(scr.texts)
    assert "MNEMOSTROMA WATCH MEMORY" in blob
    assert "ACTIVE" in blob
    assert 2 in _Pair.used  # green used for active status
