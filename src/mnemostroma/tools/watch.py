import asyncio
import curses
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

from mnemostroma.ipc_pool import IPCPool


def _fmt_ts(ts_ms: int) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts_ms / 1000))

def _ago(ts_ms: int) -> str:
    secs = int(time.time() - ts_ms / 1000)
    if secs < 60:   return f"{secs}s ago"
    if secs < 3600: return f"{secs//60}m ago"
    return f"{secs//3600}h ago"

def _connect(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None

def _fetch(conn: sqlite3.Connection, since_ms: int) -> list:
    try:
        rows = conn.execute(
            "SELECT ts, component, event, data, latency_ms, session_id, level "
            "FROM onnx_logs WHERE ts > ? ORDER BY ts DESC LIMIT 500",
            (since_ms,)
        ).fetchall()
        result = []
        for r in rows:
            try:
                data = json.loads(r["data"])
            except Exception:
                data = {}
            result.append({
                "ts": r["ts"], "component": r["component"], "event": r["event"],
                "data": data, "latency_ms": r["latency_ms"] or 0.0,
                "session_id": r["session_id"], "level": r["level"],
            })
        return result
    except Exception:
        return []

def _fetch_health(conn: sqlite3.Connection) -> dict | None:
    try:
        row = conn.execute(
            "SELECT ts, data FROM onnx_logs WHERE component='conductor.health' "
            "ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        data = json.loads(row["data"])
        data["_age_s"] = time.time() - row["ts"] / 1000
        return data
    except Exception:
        return None

_BUDGET_CACHE: dict = {"mtime": 0.0, "value": 1050.0}

def _read_budget() -> float:
    """Live RAM budget (MB) from the working config; cached by file mtime."""
    try:
        cfg = Path.home() / ".mnemostroma" / "config.json"
        mtime = cfg.stat().st_mtime
        if mtime != _BUDGET_CACHE["mtime"]:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            _BUDGET_CACHE["value"] = float(
                data.get("resources", {}).get("ram_budget_mb", 1050.0) or 1050.0
            )
            _BUDGET_CACHE["mtime"] = mtime
        return _BUDGET_CACHE["value"]
    except Exception:
        return 1050.0

def _proc_status(pid: str, proc_root: str = "/proc") -> tuple:
    """(rss_kb, swap_kb) from /proc/<pid>/status. (0, 0) on any failure."""
    rss = swap = 0
    try:
        with open(f"{proc_root}/{pid}/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
                elif line.startswith("VmSwap:"):
                    swap = int(line.split()[1])
    except Exception:
        pass
    return rss, swap

def _cgroup_file(cg_rel: str, name: str) -> str | None:
    try:
        with open(f"/sys/fs/cgroup{cg_rel}/{name}", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return None

def _memory_snapshot(proc_root: str = "/proc") -> dict:
    """Measured RAM/swap across mnemostroma processes + daemon cgroup.

    Stdlib only (/proc, /sys/fs/cgroup, config mtime cache) — no new imports,
    no extra footprint in the observed processes. Never raises; missing data
    comes back as None and the UI skips it.
    """
    out: dict = {
        "procs": 0, "rss_mb": 0.0, "swap_mb": 0.0,
        "daemon_pid": None, "anon_mb": None, "zswap_mb": None,
        "peak_mb": None, "cap_mb": None, "budget_mb": _read_budget(),
    }
    try:
        self_pid = str(os.getpid())
    except Exception:
        self_pid = None
    daemon_pid = None
    try:
        for pid in os.listdir(proc_root):
            if not pid.isdigit() or (self_pid is not None and pid == self_pid):
                continue
            try:
                with open(f"{proc_root}/{pid}/cmdline", "rb") as f:
                    raw = f.read()
            except Exception:
                continue
            # Strict token match: "-m mnemostroma" (module form) or a direct
            # "<venv>/bin/mnemostroma" script. A bare substring would also catch
            # shells whose command line merely mentions the path.
            parts = [p for p in raw.split(b"\x00") if p]
            if not parts:
                continue
            is_mod = b"-m" in parts and any(
                t == b"mnemostroma" or t.startswith(b"mnemostroma.") for t in parts
            )
            is_script = parts[0].endswith(b"/mnemostroma") or parts[0] == b"mnemostroma"
            if not (is_mod or is_script):
                continue
            rss, swap = _proc_status(pid, proc_root)
            out["procs"] += 1
            out["rss_mb"] += rss / 1024
            out["swap_mb"] += swap / 1024
            if daemon_pid is None and parts[-1] == b"run":
                daemon_pid = pid
    except Exception:
        pass
    out["rss_mb"] = round(out["rss_mb"], 1)
    out["swap_mb"] = round(out["swap_mb"], 1)
    if daemon_pid:
        out["daemon_pid"] = int(daemon_pid)
        try:
            cg_rel = None
            with open(f"{proc_root}/{daemon_pid}/cgroup", encoding="utf-8") as f:
                for line in f:
                    # cgroup v2: "0::<relative path>"
                    if "::" in line:
                        cg_rel = line.split("::", 1)[1].strip()
                        break
            if cg_rel:
                stat = _cgroup_file(cg_rel, "memory.stat") or ""
                vals = {}
                for line in stat.splitlines():
                    kv = line.split()
                    if len(kv) == 2 and kv[1].lstrip("-").isdigit():
                        vals[kv[0]] = int(kv[1])
                if "anon" in vals:
                    out["anon_mb"] = round(vals["anon"] / 1048576, 1)
                if "zswap" in vals:
                    out["zswap_mb"] = round(vals["zswap"] / 1048576, 1)
                peak = _cgroup_file(cg_rel, "memory.peak")
                if peak and peak.isdigit():
                    out["peak_mb"] = round(int(peak) / 1048576, 1)
                cap = _cgroup_file(cg_rel, "memory.max")
                if cap and cap.isdigit():
                    out["cap_mb"] = round(int(cap) / 1048576, 1)
        except Exception:
            pass
    return out

class WatchUI:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        curses.curs_set(0) # Hide cursor
        self.stdscr.nodelay(True) # Non-blocking input
        
        # Initialize colors
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)   # Title
        curses.init_pair(2, curses.COLOR_GREEN, -1)  # OK / Active
        curses.init_pair(3, curses.COLOR_YELLOW, -1) # Warning
        curses.init_pair(4, curses.COLOR_RED, -1)    # Error
        curses.init_pair(5, curses.COLOR_BLUE, -1)   # Idle
        curses.init_pair(6, 8, -1)                   # Dim (if supported)

    def draw(self, logs: list, health: dict | None, db_path: Path, interval: int, window_sec: int, is_history: bool = False):
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        
        now_str = time.strftime("%H:%M:%S")
        y = 0

        # Title bar
        self.stdscr.addstr(y, 2, "─" * (w - 4), curses.A_DIM)
        y += 1
        self.stdscr.addstr(y, 2, "  MNEMOSTROMA WATCH  ", curses.A_BOLD | curses.color_pair(1))
        self.stdscr.addstr(f"│  {now_str}  ", curses.A_DIM)
        mode_str = f" { '[HISTORIC]' if is_history else '[LIVE]' } "
        self.stdscr.addstr(mode_str, curses.A_REVERSE | curses.color_pair(3 if is_history else 2))
        y += 1
        self.stdscr.addstr(y, 2, f"  db: {db_path.name}  window: {window_sec}s", curses.A_DIM)
        y += 1
        self.stdscr.addstr(y, 2, "─" * (w - 4), curses.A_DIM)
        y += 2

        # Status & Health (Always show if available)
        errors = [l for l in logs if l["level"] == "ERROR"]
        warns = [l for l in logs if l["level"] == "WARNING"]
        
        if not logs and not health:
            self.stdscr.addstr(y, 2, "● ", curses.color_pair(5))
            self.stdscr.addstr("READY / STANDBY", curses.A_BOLD)
            self.stdscr.addstr("  Waiting for daemon activity...")
            y += 2
        else:
            status_pair = 4 if errors else (3 if is_history else 2)
            status_text = "● ACTIVE " if not is_history else "● READY  "
            
            self.stdscr.addstr(y, 2, status_text, curses.color_pair(status_pair) | curses.A_BOLD)
            # Measured memory: totals across mnemostroma processes + daemon cgroup.
            # Replaces the old single ram_mb figure (index accounting, often 0 or stale).
            mem = _memory_snapshot()
            budget = mem["budget_mb"]
            total = mem["rss_mb"] + mem["swap_mb"]
            mem_color = 2 if total < 0.7 * budget else 3 if total < budget else 4
            self.stdscr.addstr(" MEM: ", curses.A_DIM)
            self.stdscr.addstr(f"ram {mem['rss_mb']:.0f}MB swap {mem['swap_mb']:.0f}MB",
                               curses.color_pair(mem_color) | curses.A_BOLD)
            detail = []
            if mem["anon_mb"] is not None:
                d = f"daemon {mem['anon_mb']:.0f}"
                if mem["zswap_mb"]:
                    d += f"+{mem['zswap_mb']:.0f}swap"
                detail.append(d)
            if mem["peak_mb"] is not None:
                peak_s = f"peak {mem['peak_mb']:.0f}"
                if mem["cap_mb"] is not None:
                    peak_s += f"/{mem['cap_mb']:.0f}"
                detail.append(peak_s)
            detail.append(f"budget {budget:.0f}")
            self.stdscr.addstr(("  " + " · ".join(detail))[:max(w - 8, 0)], curses.A_DIM)
            if health:
                active_vars = health.get('active_variables', [])
                if active_vars:
                    self.stdscr.addstr(f"  vars: {len(active_vars)}", curses.A_DIM)
                age = health.get('_age_s')
                if age is not None and age > 300:
                    # DB-fallback row is older than the live window: mark it, don't trust it.
                    self.stdscr.addstr(f"  health STALE {int(age // 60)}m", curses.color_pair(3))
            
            self.stdscr.addstr(f"  events: {len(logs)}", curses.A_DIM)
            if errors: self.stdscr.addstr(f"  err: {len(errors)}", curses.color_pair(4))
            if warns: self.stdscr.addstr(f"  warn: {len(warns)}", curses.color_pair(3))
            y += 2

        if logs:
            by_comp = defaultdict(list)
            for l in logs: by_comp[l["component"]].append(l)

            filter_logs = by_comp.get("observer.filter", [])
            score_logs = by_comp.get("observer.score", [])
            if filter_logs or score_logs:
                # Section: Observer (header only when it has rows)
                self.stdscr.addstr(y, 2, "OBSERVER", curses.color_pair(1) | curses.A_BOLD)
                y += 1
                self.stdscr.addstr(y, 2, "─" * 20, curses.A_DIM)
                y += 1

                if filter_logs:
                    dist = Counter(l["data"].get("importance") for l in filter_logs)
                    dist_str = " ".join([f"{k}x{v}" for k, v in dist.items()])
                    self.stdscr.addstr(y, 4, f"filter: {dist_str}")
                    y += 1

            if score_logs:
                avg_s = sum(l["data"].get("score", 0) for l in score_logs) / len(score_logs)
                self.stdscr.addstr(y, 4, f"score:  avg {avg_s:.3f}")
                y += 1

            search_logs = by_comp.get("matrix.search", [])
            conflict_logs = by_comp.get("tuner.conflict", [])
            # Section: Search & Memory (header only when it has rows)
            if (search_logs or conflict_logs) and y < h - 4:
                y += 1
                self.stdscr.addstr(y, 2, "SEARCH & MEMORY", curses.color_pair(1) | curses.A_BOLD)
                y += 1
                if search_logs:
                    lats = [l["latency_ms"] for l in search_logs if l["latency_ms"]]
                    avg_lat = sum(lats)/len(lats) if lats else 0
                    self.stdscr.addstr(y, 4, f"search: {len(search_logs)} q  avg {avg_lat:.1f}ms", curses.color_pair(2 if avg_lat < 25 else 3))
                    y += 1

                if conflict_logs:
                    hits = sum(1 for l in conflict_logs if l["data"].get("conflict_detected"))
                    self.stdscr.addstr(y, 4, f"conflicts: {hits} detected / {len(conflict_logs)} checked", curses.color_pair(4 if hits else 2))
                    y += 1

            # Section: Experience signals
            exp_logs = by_comp.get("experience.signal", [])
            if exp_logs and y < h - 4:
                y += 1
                self.stdscr.addstr(y, 2, "EXPERIENCE LAYER", curses.color_pair(1) | curses.A_BOLD)
                y += 1
                for l in exp_logs[:2]:
                    if y >= h - 2: break
                    tag = l["data"].get("tag", "?")
                    type_str = l["data"].get("type", "?")
                    self.stdscr.addstr(y, 4, f"▸ {tag} [{type_str}]", curses.color_pair(2 if type_str=="DO_THIS" else 3))
                    y += 1

            # Error log (last 2)
            if errors and y < h - 4:
                y += 1
                self.stdscr.addstr(y, 2, "LATEST ERRORS", curses.color_pair(4) | curses.A_BOLD)
                y += 1
                for e in errors[:2]:
                    if y >= h - 1: break
                    err_msg = e["data"].get("error",'')[:w-30]
                    self.stdscr.addstr(y, 4, f"✗ [{_fmt_ts(e['ts'])}] {err_msg}", curses.color_pair(4))
                    y += 1

        self.stdscr.addstr(h-1, 2, "Press 'q' or Ctrl+C to exit", curses.A_DIM)
        self.stdscr.refresh()

async def run_watch_curses(stdscr, db_path: Path, interval: int, window_sec: int):
    ui = WatchUI(stdscr)
    conn = _connect(db_path)
    if not conn:
        return

    sock_path = str(db_path.parent / "daemon.sock")
    pool = IPCPool(sock_path, size=1)
    try:
        await pool.start()
    except Exception:
        pool = None # Degraded mode: SQLite only

    try:
        while True:
            # Check for input
            ch = stdscr.getch()
            if ch == ord('q'): break
            
            # Logic: If no events in last 30s, check if there's anything in last 5m.
            # If still nothing, check if the DB file was modified recently (daemon is alive).
            since_ms_live = int((time.time() - window_sec) * 1000)
            logs = _fetch(conn, since_ms_live)
            is_history = False
            
            if not logs:
                since_ms_recent = int((time.time() - 300) * 1000) # 5 minutes
                logs = _fetch(conn, since_ms_recent)
                if not logs:
                    # Check DB file modification time as a last resort for "liveness"
                    db_mtime_age = time.time() - db_path.stat().st_mtime
                    if db_mtime_age < 300: # 5 minutes
                        # Still fetch top logs for context, but keep is_history=False
                        logs = _fetch(conn, 0)[:50]
                        is_history = False
                    else:
                        # Truly historic
                        logs = _fetch(conn, 0)[:50]
                        is_history = True
                else:
                    is_history = False # Still consider "live" if active in last 5m
            
            # Hybrid Health: IPC first, then fallback to DB log
            health = None
            if pool:
                try:
                    # ctx_active returns {ram_mb, ram_index_count, active_variables, ...}
                    health = await pool.call("ctx_active", {})
                except Exception:
                    health = None
            
            if health is None:
                health = _fetch_health(conn)
            
            ui.draw(logs, health, db_path, interval, window_sec, is_history=is_history)
            await asyncio.sleep(interval)
    finally:
        if pool: await pool.stop()
        conn.close()

def run_watch(db_path: Path, interval: int = 2, window_sec: int = 30):
    """Main watch loop. Falls back to text mode if curses unavailable."""
    try:
        asyncio.run(curses.wrapper(run_watch_curses, db_path, interval, window_sec))
    except (KeyboardInterrupt, SystemExit):
        pass
    except Exception as e:
        # Fallback to simple text mode
        print(f"⚠️  Watch failed: {e.__class__.__name__}. Switching to text mode...")
        _run_watch_text(db_path, interval, window_sec)

def _run_watch_text(db_path: Path, interval: int, window_sec: int):
    """Simple text-based watch output (no curses)."""
    conn = _connect(db_path)
    if not conn:
        print(f"❌ Cannot connect to {db_path}")
        return

    try:
        count = 0
        while True:
            count += 1
            print(f"\n📊 Mnemostroma Watch — Refresh #{count} ({_fmt_ts(int(time.time() * 1000))})")
            print("=" * 80)

            since_ms = int((time.time() - window_sec) * 1000)
            logs = _fetch(conn, since_ms)

            if logs:
                print(f"Last {len(logs)} events ({window_sec}s window):")
                for i, log in enumerate(logs[:10], 1):
                    level_icon = "✓" if log["level"] == "INFO" else "⚠️ " if log["level"] == "WARNING" else "✗"
                    print(f"  {i}. [{_fmt_ts(log['ts'])}] {level_icon} {log['component']} — {log['event']}")
            else:
                print(f"No events in last {window_sec}s (showing history)")
                logs = _fetch(conn, 0)[:10]
                for i, log in enumerate(logs, 1):
                    print(f"  {i}. [{_fmt_ts(log['ts'])}] {log['component']} — {log['event']}")

            health = _fetch_health(conn)
            mem = _memory_snapshot()
            dline = f"ram {mem['rss_mb']:.0f}MB swap {mem['swap_mb']:.0f}MB"
            if mem["anon_mb"] is not None:
                dline += f" (daemon {mem['anon_mb']:.0f}MB"
                if mem["zswap_mb"]:
                    dline += f" + {mem['zswap_mb']:.0f}MB zswap"
                dline += ")"
            if mem["peak_mb"] is not None:
                dline += f" peak {mem['peak_mb']:.0f}MB"
                if mem["cap_mb"] is not None:
                    dline += f"/{mem['cap_mb']:.0f}MB"
            dline += f" | budget {mem['budget_mb']:.0f}MB"
            print(f"\nMEM: {dline}")
            if health:
                age = health.get('_age_s') or 0
                stale = f" STALE {int(age // 60)}m" if age > 300 else ""
                ram = health.get('ram_mb')
                ram_s = f"{ram:.1f}MB" if isinstance(ram, (int, float)) else "?"
                print(f"Health{stale}: Sessions={health.get('session_count', '?')}, RAM={ram_s}")

            print(f"\nPress Ctrl+C to exit | Next refresh in {interval}s...")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n✓ Watch stopped")
    finally:
        conn.close()
