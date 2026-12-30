# SPDX-License-Identifier: FSL-1.1-MIT
"""Watchdog — detects crashes and hangs of the daemon and proxy.

Separated into 2 phases:
1. Boot Phase: Wait up to 100s for first heartbeat.
2. Active Phase: Check every 15s for stagnation (120s threshold).
"""
import asyncio
import contextlib
import json
import logging
import os
import signal
import time
import urllib.error
import urllib.request
from pathlib import Path

from mnemostroma.config import Config, HttpConfig, SseConfig
from mnemostroma.ipc_channel import channel_exists, open_channel

logger = logging.getLogger("mnemostroma.watchdog")

_MNEMO_DIR      = Path.home() / ".mnemostroma"
_HEARTBEAT_FILE = _MNEMO_DIR / "daemon.heartbeat"
_SOCKET_PATH    = _MNEMO_DIR / "daemon.sock"
_PID_DAEMON     = _MNEMO_DIR / "daemon.pid"
_PID_PROXY      = _MNEMO_DIR / "proxy.pid"
_READY_FILE     = _MNEMO_DIR / "daemon.ready"  # there from the bind of the socket to the stop
_CONFIG_PATH    = _MNEMO_DIR / "config.json"

# Default fallback values (will be overwritten by config.json)
HEARTBEAT_TIMEOUT = 120
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)  # Windows has one way to kill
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
    if not channel_exists(_SOCKET_PATH):
        return False
    try:
        _, w = await asyncio.wait_for(
            open_channel(_SOCKET_PATH),
            timeout=2.0,
        )
        w.close()
        await w.wait_closed()
        return True
    except Exception:
        return False


async def _daemon_ready() -> bool:
    """The heartbeat alone may be the last one of a daemon that is already gone."""
    return _READY_FILE.exists() and _heartbeat_ok(20) and await _socket_responsive()


async def _daemon_answers(timeout: float = 5.0) -> bool:
    """Any reply counts: it takes a running event loop, while the heartbeat has its own thread."""
    async def ask() -> bool:
        reader, writer = await open_channel(_SOCKET_PATH)
        try:
            writer.write(json.dumps({"id": 1, "tool": "daemon_status", "args": {}}).encode() + b"\n")
            await writer.drain()
            return bool(await reader.readline())
        finally:
            writer.close()

    try:
        return await asyncio.wait_for(ask(), timeout)
    except (OSError, ValueError, TimeoutError):
        return False


async def _sse_healthy(timeout: int = 2, port: int = 8765) -> bool:
    """TCP connect check — embedded SSE server."""
    return await _port_open(port, timeout)


async def _http_healthy(timeout: int = 2, port: int = 8768) -> bool:
    """TCP connect check — embedded MCP HTTP server."""
    return await _port_open(port, timeout)


async def _port_open(port: int, timeout: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port),
            timeout=timeout,
        )
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


async def _proxy_healthy(timeout: int, port: int = 8767) -> bool:
    """GET /health — 200 и {"status":"ok"}; без сертификата прокси отвечает по HTTP.

    TCP-connect недостаточно: слушающий сокет переживает зависшее приложение
    и даёт ложное «proxy checks ok».
    """
    import ssl as _ssl

    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    writer = None
    try:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, ssl=ctx),
                timeout=timeout,
            )
        except _ssl.SSLError:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port),
                timeout=timeout,
            )
        writer.write(
            b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        # Read to EOF: headers and body may arrive in separate chunks, and a single
        # read() then sees "200" without the body and condemns a healthy proxy.
        raw = await asyncio.wait_for(reader.read(), timeout=timeout)
        head, _, body = raw.decode("utf-8", "replace").partition("\r\n\r\n")
        status_line = head.split("\r\n")[0]
        if " 200 " not in status_line:
            logger.warning("proxy /health status: %s", status_line)
            return False
        if '"status":"ok"' not in body.replace(" ", ""):
            logger.warning("proxy /health unexpected body: %.200r", body)
            return False
        return True
    except Exception as e:
        logger.warning("proxy /health failed: %r", e)
        return False
    finally:
        if writer is not None:
            writer.close()
            # The verdict is already made; a failed TLS/socket shutdown changes nothing.
            with contextlib.suppress(OSError):
                await writer.wait_closed()


def _is_ours(pid: int) -> bool:
    """False if the pid of a dead process now belongs to somebody else."""
    import psutil

    from mnemostroma.core.proc_match import is_mnemostroma_cmdline, uses_our_home
    try:
        proc = psutil.Process(pid)
        return is_mnemostroma_cmdline(proc.cmdline()) and uses_our_home(proc)
    except psutil.Error:
        return False


def _kill(pid_file: Path, sig: signal.Signals = _SIGKILL) -> None:
    try:
        pid = int(pid_file.read_text().strip())
        if not _is_ours(pid):
            logger.warning(f"{pid_file.name} is stale: PID {pid} is not our process, not killing")
            return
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
    """Kill orphan/duplicate daemon instances that share our data directory.

    ``known_pid`` (the official daemon from daemon.pid) is never killed here:
    SIGKILL would drop its queued observations. With ``known_pid=None`` every
    instance is an orphan. Daemons of another HOME are left alone.

    Returns count of killed processes.
    """
    try:
        # Was `pgrep -f "python.*-m mnemostroma run"`, which is matched against
        # the *whole* command line: any other process whose text mentions that
        # string (a shell, a grep, an editor) was returned here and SIGKILLed.
        # Match on argv tokens instead — see core.proc_match.
        from mnemostroma.core.proc_match import iter_daemon_processes, uses_our_home

        my_pid = os.getpid()
        pids = [
            p.pid for p in iter_daemon_processes(skip_pids={my_pid})
            if p.pid != known_pid and uses_our_home(p)
        ]

        if not pids:
            return 0

        logger.warning(f"Found stray daemon instances {pids} (official: {known_pid})")

        killed = 0
        for pid in pids:
            try:
                os.kill(pid, _SIGKILL)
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


def _daemon_http_alive(timeout: float = 5.0, any_status: bool = False) -> bool:
    """Настоящая проверка живости: HTTP 200 от read-сервера (8762).

    В отличие от голого коннекта, ответ требует живого event loop демона.
    Блокирующий вызов до `timeout` секунд — для watchdog-каденса приемлемо.
    ``any_status``: an error page is an answer too, the event loop runs.
    """
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:8762/health", timeout=timeout
        ) as r:
            return r.status == 200
    except urllib.error.HTTPError:
        return any_status
    except Exception:
        return False


def _kill_daemon() -> None:
    _kill(_PID_DAEMON, _SIGKILL)
    _kill_all_daemon_instances()
    _clean_socket()


# At 15 s between the checks and up to 5 s for an answer: 2 to 3 minutes of silence.
_SILENT_KILL_STRIKES = 8
_silent_streak = 0
_answered_pid: int | None = None  # the daemon that has answered; one still loading has not


async def _check_event_loop() -> None:
    """A stuck event loop does not stop the heartbeat, so ask the daemon something."""
    global _silent_streak, _answered_pid
    pid = _read_daemon_pid()
    if await _daemon_answers():
        _answered_pid, _silent_streak = pid, 0
        return
    if pid is None or pid != _answered_pid:
        _silent_streak = 0
        return
    _silent_streak += 1
    if _silent_streak < _SILENT_KILL_STRIKES:
        logger.warning(
            f"Daemon does not answer ({_silent_streak}/{_SILENT_KILL_STRIKES}), heartbeat ok — NOT killing yet"
        )
        return
    _silent_streak = 0
    if await asyncio.to_thread(_daemon_http_alive, any_status=True):
        logger.warning("Daemon HANG-averted: no answer over IPC, but HTTP answers")
        return
    logger.error(f"Daemon HANG confirmed (heartbeat ok, no answer ×{_SILENT_KILL_STRIKES}) → SIGKILL")
    _kill_daemon()


async def _check_daemon(hb_timeout: int) -> None:  # PATCH-WD-2026-05-17
    global _stale_streak
    hb_ok = _heartbeat_ok(hb_timeout)
    if hb_ok:
        _stale_streak = 0
        await _check_event_loop()
        return

    # Heartbeat просрочен или файла нет — проверяем сокет независимо
    sock_ok = await _socket_responsive()

    if not sock_ok:
        # Нет ни heartbeat ни сокета — полная недоступность
        logger.error("Daemon UNRESPONSIVE (no heartbeat + no socket) → SIGKILL")
        _kill_daemon()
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
        _kill_daemon()
        _stale_streak = 0
    else:
        # Сокет жив, heartbeat файла нет — аномалия, daemon жив но не пишет heartbeat
        logger.warning(
            "Daemon anomaly: socket alive but heartbeat file absent — daemon may not have initialised fully"
        )


# One failed probe is not a verdict (load spike, daemon restarting under the proxy).
_PROXY_KILL_STRIKES = 3
_proxy_streak = 0


async def _check_proxy(timeout: int) -> None:
    global _proxy_streak
    if await _proxy_healthy(timeout):
        _proxy_streak = 0
        return
    _proxy_streak += 1
    if _proxy_streak < _PROXY_KILL_STRIKES:
        logger.warning(
            f"Proxy check failed ({_proxy_streak}/{_PROXY_KILL_STRIKES}) — NOT killing yet"
        )
        return
    logger.warning(f"Proxy DOWN or HANG ({_proxy_streak} checks in a row) → SIGKILL")
    _kill(_PID_PROXY, _SIGKILL)
    _proxy_streak = 0


async def _sweep_duplicates() -> None:
    """Kill stray daemons; restart the official one only if they took its socket."""
    if _kill_all_daemon_instances(known_pid=_read_daemon_pid()) == 0:
        return
    if await _socket_responsive():
        return  # the official daemon still owns the socket — leave both alone
    # A stray daemon had replaced daemon.sock: the official one is alive but
    # unreachable, and its fresh heartbeat would hide that from _check_daemon.
    logger.warning("Socket dead after sweep → restarting the official daemon")
    _kill(_PID_DAEMON, _SIGKILL)
    _clean_socket()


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
    import psutil

    from mnemostroma.core.proc_match import runs_module, uses_our_home
    pids = [
        p.pid for p in psutil.process_iter(["cmdline"])
        if runs_module(p.info.get("cmdline"), "mnemostroma.integration.mcp_stdio_adapter")
        and uses_our_home(p)
    ]

    if not pids:
        _stopped_adapters_seen_at.clear()
        return

    now = time.monotonic()
    seen_now: set[int] = set()

    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat_field = f.read().split(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            continue  # exited between the scan and the read
        except (OSError, IndexError) as e:
            logger.debug("cannot read state of PID %d: %r", pid, e)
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
                os.kill(pid, _SIGKILL)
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
        sse, http = config.sse, config.http
    except Exception as e:
        logger.warning(f"Failed to load config, using defaults: {e}")
        hb_timeout = HEARTBEAT_TIMEOUT
        check_int = CHECK_INTERVAL
        startup_failsafe = STARTUP_FAILSAFE
        proxy_timeout = PROXY_TIMEOUT  # PATCH-WD-2026-05-17
        adapter_stale_threshold = 20
        sse, http = SseConfig(), HttpConfig()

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
        d_ok = await _daemon_ready()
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
            elif _heartbeat_ok(20):
                logger.warning(f"Daemon still loading after {elapsed:.0f}s — entering Phase 2, NOT killing")
                phase1_ok = True
                break
            else:
                logger.error(
                    f"System failed to stabilize within {startup_failsafe}s "
                    f"(no heartbeat, no socket) → Emergency Exit"
                )
                _kill(_PID_DAEMON, _SIGKILL)
                _kill(_PID_PROXY, _SIGKILL)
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
            await _sweep_duplicates()

        await asyncio.gather(  # PATCH-WD-2026-05-17
            _check_daemon(hb_timeout),
            _check_proxy(proxy_timeout)
        )

        _check_stale_adapters(adapter_stale_threshold)

        # Embedded servers — warn only, do not kill daemon. They start with the socket.
        if _READY_FILE.exists():
            if sse.autostart and not await _sse_healthy(port=sse.port):
                logger.warning(f"Embedded SSE server not responding on port {sse.port} — daemon alive but SSE task may have crashed")
            if http.autostart and not await _http_healthy(port=http.port):
                logger.warning(f"Embedded HTTP server not responding on port {http.port} — daemon alive but HTTP task may have crashed")
        _notify_systemd()
        await asyncio.sleep(check_int)


if __name__ == "__main__":
    asyncio.run(run())
