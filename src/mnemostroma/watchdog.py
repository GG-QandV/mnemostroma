# SPDX-License-Identifier: FSL-1.1-MIT
"""Watchdog — detects crashes and hangs of the daemon and proxy.

Separated into 2 phases:
1. Boot Phase: Wait up to 100s for first heartbeat.
2. Active Phase: Check every 15s for stagnation (120s threshold).
"""
import asyncio
import logging
import os
import signal
import time
import urllib.request
from pathlib import Path

from mnemostroma.config import Config

logger = logging.getLogger("mnemostroma.watchdog")

_MNEMO_DIR      = Path.home() / ".mnemostroma"
_HEARTBEAT_FILE = _MNEMO_DIR / "daemon.heartbeat"
_SOCKET_PATH    = _MNEMO_DIR / "daemon.sock"
_PID_DAEMON     = _MNEMO_DIR / "daemon.pid"
_PID_PROXY      = _MNEMO_DIR / "proxy.pid"
_CONFIG_PATH    = _MNEMO_DIR / "config.json"

# Default fallback values (will be overwritten by config.json)
HEARTBEAT_TIMEOUT = 120
PROXY_TIMEOUT     = 5
CHECK_INTERVAL    = 15
STARTUP_FAILSAFE  = 100

# sd_notify — optional, for systemd WatchdogSec
try:
    import sdnotify as _sdn
    _sd = _sdn.SystemdNotifier()
    _SD = True
except ImportError:
    _SD = False


def _notify_systemd() -> None:
    if _SD:
        _sd.notify("WATCHDOG=1")


def _heartbeat_ok(timeout: int) -> bool:
    try:
        ts = int(_HEARTBEAT_FILE.read_text().strip())
        return (time.time() - ts) < timeout
    except Exception:
        return False


async def _socket_responsive() -> bool:
    """Checks that the socket accepts connections."""
    if not _SOCKET_PATH.exists():
        return False
    try:
        _, w = await asyncio.wait_for(
            asyncio.open_unix_connection(str(_SOCKET_PATH)),
            timeout=2.0,
        )
        w.close()
        await w.wait_closed()
        return True
    except Exception:
        return False


async def _sse_healthy(timeout: int = 2) -> bool:
    """TCP connect check — embedded SSE server (port 8765)."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", 8765),
            timeout=timeout,
        )
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


async def _proxy_healthy(timeout: int, port: int = 8767) -> bool:
    """HTTPS GET /health — 200 и {"status":"ok"}.

    TCP-connect недостаточно: слушающий сокет переживает зависшее приложение
    и даёт ложное «proxy checks ok».
    """
    import ssl as _ssl

    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    writer = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port, ssl=ctx),
            timeout=timeout,
        )
        writer.write(
            b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(4096), timeout=timeout)
        head, _, body = raw.decode("utf-8", "replace").partition("\r\n\r\n")
        status_line = head.split("\r\n")[0]
        if " 200 " not in status_line:
            logger.warning("proxy /health status: %s", status_line)
            return False
        return '"status":"ok"' in body.replace(" ", "")
    except Exception as e:
        logger.warning("proxy /health failed: %r", e)
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def _kill(pid_file: Path, sig: signal.Signals = signal.SIGKILL) -> None:
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, sig)
        logger.warning(f"Sent {sig.name} to PID {pid} ({pid_file.name})")
    except (FileNotFoundError, ProcessLookupError, ValueError, PermissionError):
        pass


def _read_daemon_pid() -> int | None:
    """Read daemon PID from pid file, None if missing or invalid."""
    try:
        return int(_PID_DAEMON.read_text().strip())
    except Exception:
        return None


def _kill_all_daemon_instances(known_pid: int | None = None) -> int:
    """Kill orphan/duplicate daemon instances.

    Strategy:
    - 0 found   → nothing to do
    - 1 found == known_pid → healthy official daemon, leave it alone
    - 1 found != known_pid → orphan (known_pid is dead), kill it
    - 2+ found  → duplicates detected: kill ALL, let systemd restart one clean instance

    Returns count of killed processes.
    """
    try:
        # Was `pgrep -f "python.*-m mnemostroma run"`, which is matched against
        # the *whole* command line: any other process whose text mentions that
        # string (a shell, a grep, an editor) was returned here and SIGKILLed.
        # Match on argv tokens instead — see core.proc_match.
        from mnemostroma.core.proc_match import iter_daemon_processes

        my_pid = os.getpid()
        pids = [p.pid for p in iter_daemon_processes(skip_pids={my_pid})]

        if not pids:
            return 0

        if len(pids) == 1 and pids[0] == known_pid:
            return 0  # single healthy official daemon

        if len(pids) > 1:
            logger.warning(
                f"Found {len(pids)} daemon instances {pids} — killing all for clean restart"
            )

        killed = 0
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
                logger.warning(f"Killed daemon PID {pid}")
                killed += 1
            except (ProcessLookupError, ValueError):
                pass
        return killed

    except Exception as e:
        logger.error(f"_kill_all_daemon_instances failed: {e}")
        return 0


def _clean_socket() -> None:
    _SOCKET_PATH.unlink(missing_ok=True)
    logger.info("Removed stale socket")


# Однократный stale heartbeat — НЕ вердикт: рваное чтение, scheduling-икота
# или своп дают ложные срабатывания. Убиваем только после N подряд stale.
# Счётчик сбрасывается любым свежим heartbeat. UNRESPONSIVE-ветка (нет ни
# heartbeat, ни сокета) остаётся одношаговой: два независимых мёртвых сигнала.
_STALE_KILL_STRIKES = 3
_stale_streak = 0


def _daemon_http_alive(timeout: float = 5.0) -> bool:
    """Настоящая проверка живости: HTTP 200 от read-сервера (8762).

    В отличие от голого коннекта, ответ требует живого event loop демона.
    Блокирующий вызов до `timeout` секунд — для watchdog-каденса приемлемо.
    """
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:8762/health", timeout=timeout
        ) as r:
            return r.status == 200
    except Exception:
        return False


async def _check_daemon(hb_timeout: int) -> None:  # PATCH-WD-2026-05-17
    global _stale_streak
    hb_ok = _heartbeat_ok(hb_timeout)
    if hb_ok:
        _stale_streak = 0
        return

    # Heartbeat просрочен или файла нет — проверяем сокет независимо
    sock_ok = await _socket_responsive()

    if not sock_ok:
        # Нет ни heartbeat ни сокета — полная недоступность
        logger.error("Daemon UNRESPONSIVE (no heartbeat + no socket) → SIGKILL")
        _kill(_PID_DAEMON, signal.SIGKILL)
        _kill_all_daemon_instances()
        _clean_socket()
        _stale_streak = 0
    elif _HEARTBEAT_FILE.exists():
        # Сокет отвечает, но heartbeat stale — возможно hang, возможно hiccup.
        # Вердикт только после _STALE_KILL_STRIKES подряд + живой HTTP-опрос.
        _stale_streak += 1
        if _stale_streak < _STALE_KILL_STRIKES:
            logger.warning(
                f"Daemon heartbeat stale ({_stale_streak}/{_STALE_KILL_STRIKES}), "
                f"socket ok — waiting for confirmation, NOT killing"
            )
            return
        if _daemon_http_alive():
            logger.warning(
                "Daemon HANG-averted: HTTP alive despite stale heartbeat — streak reset"
            )
            _stale_streak = 0
            return
        logger.error(
            f"Daemon HANG confirmed (socket ok, heartbeat stale "
            f">{hb_timeout}s ×{_stale_streak}, HTTP dead) → SIGKILL"
        )
        _kill(_PID_DAEMON, signal.SIGKILL)
        _kill_all_daemon_instances()
        _clean_socket()
        _stale_streak = 0
    else:
        # Сокет жив, heartbeat файла нет — аномалия, daemon жив но не пишет heartbeat
        logger.warning(
            "Daemon anomaly: socket alive but heartbeat file absent — daemon may not have initialised fully"
        )


async def _check_proxy(timeout: int) -> None:
    if not await _proxy_healthy(timeout):
        logger.warning("Proxy DOWN or HANG → SIGKILL")
        _kill(_PID_PROXY, signal.SIGKILL)


# PID → monotonic timestamp when this PID was first observed in state T.
# Cleared once the PID is no longer found in T (resumed, or gone).
_stopped_adapters_seen_at: dict[int, float] = {}


def _check_stale_adapters(threshold_sec: int) -> None:
    """Kill mcp_stdio_adapter processes stuck in Stopped (T) state.

    Each IDE owns its own adapter instance via stdin/stdout pipe — unlike
    the daemon this is NOT a singleton, so duplicates are normal and must
    never be swept. Only individual PIDs stuck in T longer than
    threshold_sec (measured from first sighting, not process age) are killed.
    Zombie (Z) processes are left alone — kill -9 is a no-op on them, only
    the parent/init reaping them clears it.
    """
    import subprocess
    try:
        result = subprocess.run(
            ["pgrep", "-f", "mcp_stdio_adapter"],
            capture_output=True, text=True,
        )
        pids = [int(p) for p in result.stdout.split()]
    except Exception as e:
        logger.error(f"_check_stale_adapters pgrep failed: {e}")
        return

    if not pids:
        _stopped_adapters_seen_at.clear()
        return

    now = time.monotonic()
    seen_now: set[int] = set()

    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat_field = f.read().split(")", 1)[1].split()[0]
        except Exception:
            continue

        if stat_field != "T":
            continue

        seen_now.add(pid)
        first_seen = _stopped_adapters_seen_at.setdefault(pid, now)
        stalled_for = now - first_seen

        if stalled_for >= threshold_sec:
            logger.warning(
                f"mcp_stdio_adapter PID {pid} stuck in T for {stalled_for:.0f}s → SIGKILL"
            )
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            _stopped_adapters_seen_at.pop(pid, None)

    # Drop bookkeeping for PIDs that resumed or disappeared.
    for pid in list(_stopped_adapters_seen_at):
        if pid not in seen_now:
            _stopped_adapters_seen_at.pop(pid, None)


async def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s watchdog %(levelname)s %(message)s",
        force=True,
    )
    
    # Load Config
    cfg_path = _CONFIG_PATH if _CONFIG_PATH.exists() else Path("config.json")
    try:
        config = Config.load(cfg_path)
        hb_timeout = config.watchdog.heartbeat_timeout_sec
        check_int = config.watchdog.check_interval_sec
        startup_failsafe = config.watchdog.startup_failsafe_sec
        proxy_timeout = getattr(config.watchdog, "proxy_timeout_sec", PROXY_TIMEOUT)  # PATCH-WD-2026-05-17
        adapter_stale_threshold = config.watchdog.adapter_stale_threshold_sec
    except Exception as e:
        logger.warning(f"Failed to load config, using defaults: {e}")
        hb_timeout = HEARTBEAT_TIMEOUT
        check_int = CHECK_INTERVAL
        startup_failsafe = STARTUP_FAILSAFE
        proxy_timeout = PROXY_TIMEOUT  # PATCH-WD-2026-05-17
        adapter_stale_threshold = 20

    logger.info(
        f"Watchdog started: check every {check_int}s, "
        f"failsafe {startup_failsafe}s, "
        f"hang threshold {hb_timeout}s"
    )
    
    # PHASE 1: Booting / Hydration Immunity  # PATCH-WD-2026-05-17
    logger.info(f"PHASE 1: Waiting for daemon & proxy ready (max {startup_failsafe}s)...")
    start_boot = time.time()
    phase1_ok = False
    while True:
        elapsed = time.time() - start_boot
        d_ok = _heartbeat_ok(20)
        p_ok = await _proxy_healthy(2)

        if d_ok and p_ok:
            logger.info(f"System healthy ({elapsed:.0f}s). Entering PHASE 2 (Active).")
            phase1_ok = True
            break

        if startup_failsafe > 20 and elapsed >= startup_failsafe - 20:
            logger.warning(
                f"Boot slow ({elapsed:.0f}s / {startup_failsafe}s max)... still waiting"
            )

        if elapsed >= startup_failsafe:
            # Последний шанс: проверить сокет отдельно от heartbeat
            sock_ok = await _socket_responsive()
            if sock_ok:
                # Сокет живой — daemon работает, heartbeat просто не записался ещё
                logger.warning(
                    f"Heartbeat absent but socket alive after {elapsed:.0f}s "
                    f"— entering Phase 2 with grace period"
                )
                phase1_ok = True
                break
            else:
                logger.error(
                    f"System failed to stabilize within {startup_failsafe}s "
                    f"(no heartbeat, no socket) → Emergency Exit"
                )
                _kill(_PID_DAEMON, signal.SIGKILL)
                _kill(_PID_PROXY, signal.SIGKILL)
                return

        _notify_systemd()  # держать systemd WatchdogSec живым во время boot
        await asyncio.sleep(5)

    _notify_systemd()  # немедленный keepalive при входе в Phase 2

    # PHASE 2: Active Monitoring
    _iteration = 0  # PATCH-WD-2026-05-17
    while True:
        _iteration += 1  # PATCH-WD-2026-05-17
        if _iteration % 10 == 0:
            logger.info(f"Watchdog alive, iteration #{_iteration}, daemon/proxy checks ok")

        # Periodic duplicate sweep — runs even when daemon appears healthy
        if _iteration % 4 == 0:
            if _kill_all_daemon_instances(known_pid=_read_daemon_pid()) > 0:
                _clean_socket()

        await asyncio.gather(  # PATCH-WD-2026-05-17
            _check_daemon(hb_timeout),
            _check_proxy(proxy_timeout)
        )

        _check_stale_adapters(adapter_stale_threshold)

        # Embedded SSE health — warn only, do not kill daemon
        if not await _sse_healthy():
            logger.warning("Embedded SSE server not responding on port 8765 — daemon alive but SSE task may have crashed")
        _notify_systemd()
        await asyncio.sleep(check_int)


if __name__ == "__main__":
    asyncio.run(run())
