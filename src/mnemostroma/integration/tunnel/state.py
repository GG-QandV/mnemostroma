# SPDX-License-Identifier: FSL-1.1-MIT
# tunnel/state.py — единственный читатель URL и token для всего UI слоя.
# Latency: <1ms (disk read).

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from enum import Enum
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from mnemostroma.core.proc_match import runs_module, uses_our_home

logger = logging.getLogger("mnemostroma.tunnel.state")

_ADAPTER_MODULE = "mnemostroma.integration.mcp_oauth_adapter"


def _import_psutil() -> bool:
    global psutil, _PSUTIL
    try:
        import psutil
        _PSUTIL = True
    except ImportError:
        _PSUTIL = False
    return _PSUTIL


_PSUTIL = False
_import_psutil()


def _get_base() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("USERPROFILE") or os.path.expanduser("~")
        return Path(base) / ".mnemostroma"
    return Path.home() / ".mnemostroma"


_BASE = _get_base()
_URL_FILE = _BASE / "tunnel_url"
_PID_FILE = _BASE / "serveo_tunnel.pid"
# Каноническое хранилище URL (пишет manager._save_tunnel_url).
# Flat-алиас tunnel_url удаляют serveo-stop/cli-stop/_cleanup_stale_files,
# поэтому при его отсутствии читаем отсюда — safety net для трея и адаптеров.
_URLS_DIR = _BASE / "tunnel_urls"

_CLOUDFLARED_PROCESS_NAMES: frozenset[str] = frozenset({
    "cloudflared",
    "cloudflared.exe",
})
_CLOUDFLARED_PID_NAME = "cloudflared.pid"

ADAPTER_PORT = 8769
TUNNEL_UNIT = "mnemostroma-tunnel"
LOG_LIMIT_BYTES = 5 * 1024 * 1024
# The login build_ssh_cmd() uses; nobody types it by hand.
_OUR_SERVEO_LOGIN = re.compile(r"(?<!\S)mnemo-[0-9a-f]{8}@serveo\.net(?!\S)")
_SSH_NAMES = frozenset({"ssh", "ssh.exe", "autossh", "autossh.exe"})


class PortBusyError(RuntimeError):
    """The adapter port is held by a process that is not ours to stop."""


class TunnelState(str, Enum):
    ACTIVE  = "active"    # PID жив + URL получен
    STALE   = "stale"     # PID жив, URL ещё нет (запускается или завис)
    DEAD    = "dead"      # нет ни PID, ни URL


class TunnelSnapshot(NamedTuple):
    state:  TunnelState
    url:    str | None
    pid:    int | None


def _is_pid_alive(pid: int) -> bool:
    """Кросс-платформенная проверка PID. psutil предпочтительнее."""
    if _PSUTIL:
        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
    except PermissionError:
        return True   # Win: процесс есть, нет прав на query


# ─── Files only the owner may read ────────────────────────────────────────────

def _private_fd(path: Path, flags: int) -> int:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o600)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)  # the file may predate this rule
    return fd


def write_private(path: Path, text: str) -> None:
    """Atomically write a file that is never readable by others."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with os.fdopen(_private_fd(tmp, os.O_TRUNC), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def open_private_log(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.fdopen(_private_fd(path, os.O_APPEND), "a", encoding="utf-8")


def rotate_log(path: Path, limit: int = LOG_LIMIT_BYTES) -> None:
    """Copy to <name>.1 and truncate, so an open append handle stays valid."""
    try:
        if path.stat().st_size <= limit:
            return
        backup = path.with_name(path.name + ".1")
        with open(path, "rb") as src, os.fdopen(_private_fd(backup, os.O_TRUNC), "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.truncate(path, 0)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.warning("log rotation failed for %s: %s", path, e)


# ─── PID records: a pid alone may belong to a stranger by now ─────────────────

def _start_file(path: Path) -> Path:
    # A sidecar, so the pid file itself stays a bare number for its other readers.
    return path.with_name(path.name + ".start")


def write_pid_record(path: Path, pid: int) -> None:
    path.write_text(str(pid), encoding="utf-8")
    try:
        started = psutil.Process(pid).create_time()
    except (psutil.Error, TypeError, ValueError):
        _start_file(path).unlink(missing_ok=True)
        return
    _start_file(path).write_text(f"{pid} {started}", encoding="utf-8")


def remove_pid_record(path: Path) -> None:
    for f in (path, _start_file(path)):
        try:
            f.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("cannot remove %s: %s", f, e)


def recorded_process(path: Path, looks_ours) -> psutil.Process | None:
    """The live process a pid file points to, if it is still the one recorded.

    ``looks_ours`` decides for pid files written without a start time.
    """
    pid = _read_pid_file(path)
    if pid is None or pid <= 0:
        return None
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        try:
            saved_pid, started = _start_file(path).read_text(encoding="utf-8").split()
            if int(saved_pid) == pid:
                return proc if abs(proc.create_time() - float(started)) < 2 else None
        except (OSError, ValueError):
            pass  # old format
        return proc if looks_ours(proc) else None
    except psutil.Error:
        return None


# ─── Which processes are ours ─────────────────────────────────────────────────

def is_own_adapter(proc) -> bool:
    try:
        return runs_module(proc.cmdline(), _ADAPTER_MODULE) and uses_our_home(proc)
    except psutil.Error:
        return False


def is_own_ssh(proc) -> bool:
    try:
        argv = proc.cmdline()
        if not argv or Path(argv[0]).name.lower() not in _SSH_NAMES:
            return False
        return bool(_OUR_SERVEO_LOGIN.search(" ".join(argv))) and uses_our_home(proc)
    except psutil.Error:
        return False


def is_manager_cmdline(argv: list[str]) -> bool:
    """True only for the argv of ``mnemostroma tunnel start --foreground``."""
    if not argv:
        return False
    name = Path(argv[0]).name.lower()
    scripts = ("mnemostroma", "mnemostroma.exe", "mnemostroma-script.py")
    if name.startswith("python") and "-m" in argv:
        rest = argv[argv.index("-m") + 1:]
        tail = rest[1:] if rest[:1] == ["mnemostroma"] else []
    elif name.startswith("python"):
        tail = argv[2:] if len(argv) > 1 and Path(argv[1]).name in scripts else []
    else:
        tail = argv[1:] if name in scripts else []
    return tail[:2] == ["tunnel", "start"] and "--foreground" in tail


def _looks_own_cloudflared(proc) -> bool:
    try:
        argv = " ".join(proc.cmdline()).lower()
        return _is_own_tunnel_process(proc.name(), argv, proc.exe(), proc.pid)
    except psutil.Error:
        return False


def own_tunnel_processes() -> list[tuple[str, psutil.Process]]:
    """Our running tunnel processes: managers first, then what they serve."""
    found: dict[int, tuple[str, psutil.Process]] = {}
    managers: list[psutil.Process] = []
    others: list[tuple[str, psutil.Process]] = []
    for proc in psutil.process_iter():
        if proc.pid == os.getpid():
            continue
        try:
            if is_manager_cmdline(proc.cmdline()) and uses_our_home(proc):
                managers.append(proc)
            elif is_own_adapter(proc):
                others.append(("OAuth adapter", proc))
            elif is_own_ssh(proc):
                others.append(("Serveo tunnel", proc))
        except psutil.Error:
            continue
    for manager in managers:
        found[manager.pid] = ("tunnel manager", manager)
        try:
            children = manager.children(recursive=True)
        except psutil.Error:
            continue
        others.extend(("tunnel child", child) for child in children)
    cloudflared = recorded_process(cloudflared_pid_file(), _looks_own_cloudflared)
    if cloudflared is not None:
        others.append(("cloudflared", cloudflared))
    for label, proc in others:
        found.setdefault(proc.pid, (label, proc))
    return list(found.values())


def stop_process(proc, timeout: float = 3) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except psutil.TimeoutExpired:
        proc.kill()


def tunnel_unit_active() -> bool:
    """True if the systemd user unit runs or is about to be restarted."""
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return False
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", TUNNEL_UNIT],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("cannot query %s: %s", TUNNEL_UNIT, e)
        return False
    return res.stdout.strip() in ("active", "activating", "reloading", "deactivating")


# ─── Snapshot ─────────────────────────────────────────────────────────────────

def _state_pid_alive(pid: int) -> bool:
    if not _PSUTIL:
        return _is_pid_alive(pid)
    return recorded_process(_PID_FILE, lambda p: is_own_adapter(p) or is_own_ssh(p)) is not None


def _find_own_tunnel_pid() -> int | None:
    """A running tunnel of ours that the pid file does not point to."""
    if not _PSUTIL:
        return None
    for proc in psutil.process_iter(["name"]):
        name = (proc.info.get("name") or "").lower()
        if not (name.startswith("python") or name in _SSH_NAMES):
            continue
        if is_own_adapter(proc) or is_own_ssh(proc):
            return proc.pid
    return None


def read_snapshot() -> TunnelSnapshot:
    """
    Читает состояние туннеля из файловой системы.
    Правило: _cleanup_stale_files() вызывается ТОЛЬКО если PID-файл
    существует и PID мёртв. Если PID-файла нет — не трогаем URL.
    """
    pid: int | None = None
    pid_file_exists = _PID_FILE.exists()
    pid_alive = False

    if pid_file_exists:
        try:
            pid = int(_PID_FILE.read_text(encoding="utf-8").strip())
            pid_alive = _state_pid_alive(pid)
        except Exception as e:
            logger.warning("unreadable tunnel pid file: %s", e)
            pid = None

    url: str | None = None
    if _URL_FILE.exists():
        try:
            raw = _URL_FILE.read_text(encoding="utf-8").strip()
            if raw:
                url = raw
        except (OSError, UnicodeDecodeError) as e:
            _warn_unreadable(_URL_FILE, e)

    if url is None:
        # Flat-алиас удалён (serveo-stop/cli-stop/stale-cleanup), а туннель
        # может быть жив (attach-mode): берём из canonical store.
        url = _read_canonical_url()

    if not pid_alive and (pid_file_exists or url):
        found = _find_own_tunnel_pid()
        if found is not None:
            pid, pid_alive = found, True

    if pid_alive and url:
        return TunnelSnapshot(TunnelState.ACTIVE, url, pid)

    if pid_alive:
        return TunnelSnapshot(TunnelState.STALE, None, pid)

    # No process yet, but the service is starting or reconnecting.
    if (pid_file_exists or url) and tunnel_unit_active():
        return TunnelSnapshot(TunnelState.STALE, url, None)

    if pid_file_exists:
        _cleanup_stale_files()
    return TunnelSnapshot(TunnelState.DEAD, None, None)


def _cleanup_stale_files() -> None:
    remove_pid_record(_PID_FILE)
    try:
        _URL_FILE.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("cannot remove %s: %s", _URL_FILE, e)


def force_kill_tunnel() -> bool:
    """Уничтожает процесс по PID-файлу. Возвращает True если был убит."""
    snap = read_snapshot()
    if snap.pid is None:
        _cleanup_stale_files()
        return False
    try:
        if _PSUTIL:
            proc = psutil.Process(snap.pid)
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except psutil.TimeoutExpired:
                proc.kill()
        else:
            import signal
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(snap.pid)],
                    capture_output=True
                )
            else:
                os.kill(snap.pid, signal.SIGTERM)
                time.sleep(2)
                try:
                    os.kill(snap.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    except Exception as e:
        logger.warning("force_kill_tunnel error: %s", e)
    finally:
        _cleanup_stale_files()
    return True


# ─── Orphan hunt: ТОЛЬКО свои процессы ─────────────────────────────────────────

def _own_cloudflared_exe() -> Path:
    """Путь к cloudflared, который скачивает и запускает сама Mnemostroma."""
    return (_BASE / "bin" / "cloudflared").resolve()


def cloudflared_pid_file() -> Path:
    """PID-файл нашего cloudflared (quick tunnel)."""
    return _BASE / _CLOUDFLARED_PID_NAME


def save_cloudflared_pid(pid: int | None) -> None:
    """Сохраняет/удаляет PID нашего cloudflared для точного kill без «охоты»."""
    path = cloudflared_pid_file()
    try:
        if pid is None:
            remove_pid_record(path)
        else:
            write_pid_record(path, pid)
    except OSError as e:
        logger.warning("save_cloudflared_pid error: %s", e)


def _read_pid_file(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _pid_cgroup(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return ""


def _is_own_tunnel_process(name: str, cmdline: str, exe: str | None, pid: int) -> bool:
    """
    True only for tunnel processes that Mnemostroma owns.

    The process name alone (`cloudflared`, `ssh`) is not enough: that killed the
    tunnels of other services. Ownership is decided by the binary path, the cgroup
    or the command line; the name is only a first filter.
    """
    name_lower = (name or "").lower()
    exe_path = (exe or "").lower()

    is_cloudflared = (
        name_lower in _CLOUDFLARED_PROCESS_NAMES
        or (exe_path and os.path.basename(exe_path) in _CLOUDFLARED_PROCESS_NAMES)
    )
    base_lower = str(_BASE).lower()
    if name_lower in _SSH_NAMES and _OUR_SERVEO_LOGIN.search(cmdline):
        return True
    is_own_serveo_ssh = name_lower == "ssh" and base_lower in cmdline

    if not (is_cloudflared or is_own_serveo_ssh):
        return False

    # наш бинарь ~/.mnemostroma/bin/cloudflared
    if exe_path:
        try:
            if Path(exe_path).resolve() == _own_cloudflared_exe():
                return True
        except OSError:
            pass
    # cmdline ссылается на каталог Mnemostroma (~/.mnemostroma/...)
    if base_lower and base_lower in cmdline:
        return True
    # страховка: процесс в cgroup Mnemostroma
    return "mnemostroma" in _pid_cgroup(pid).lower()


def kill_orphan_tunnel_processes() -> list[int]:
    """
    Kill only our own orphaned tunnel processes: cloudflared from ~/.mnemostroma,
    mcp_oauth_adapter and serveo ssh started by Mnemostroma.

    Other tunnels (the system cloudflared.service or any cloudflared outside
    ~/.mnemostroma) are left alone. Needs psutil.
    """
    if not _import_psutil():
        logger.warning("psutil not available, skipping orphan hunt")
        return []

    own_adapter_pid = _read_pid_file(_PID_FILE)
    killed: list[int] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline", "exe"]):
        try:
            if proc.pid == os.getpid() or proc.pid == own_adapter_pid:
                continue
            argv = proc.info.get("cmdline") or []
            if _OUR_SERVEO_LOGIN.search(" ".join(argv)) and not uses_our_home(proc):
                continue  # a tunnel of a test stand with another HOME
            is_adapter = runs_module(argv, _ADAPTER_MODULE) and uses_our_home(proc)
            if not is_adapter and not _is_own_tunnel_process(
                proc.info.get("name") or "",
                " ".join(argv).lower(),
                proc.info.get("exe"),
                proc.pid,
            ):
                continue
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except psutil.TimeoutExpired:
                proc.kill()
            killed.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    _cleanup_stale_files()
    return killed


def kill_own_cloudflared() -> bool:
    """
    Точечно останавливает НАШ cloudflared по PID из cloudflared.pid.
    Никакого поиска по имени — чужие туннели не затрагиваются.
    """
    pid_file = cloudflared_pid_file()
    pid = _read_pid_file(pid_file)
    if pid is None:
        return False

    killed = False
    if _PSUTIL:
        proc = recorded_process(pid_file, _looks_own_cloudflared)
        if proc is None:
            remove_pid_record(pid_file)  # gone, or the pid is somebody else's now
            return False
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except psutil.TimeoutExpired:
                proc.kill()
            killed = True
        except psutil.NoSuchProcess:
            killed = False
        except psutil.AccessDenied:
            logger.warning("kill_own_cloudflared: access denied pid=%s", pid)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(2)
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            killed = True
        except ProcessLookupError:
            killed = False
        except OSError as e:
            logger.warning("kill_own_cloudflared error: %s", e)

    remove_pid_record(pid_file)
    return killed


# ─── Adapter port ─────────────────────────────────────────────────────────────

def _adapter_port(argv: list[str]) -> int:
    if "--port" in argv[:-1]:
        with contextlib.suppress(ValueError):
            return int(argv[argv.index("--port") + 1])
    return ADAPTER_PORT


def _port_in_use(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    with socket.socket() as probe:
        if sys.platform != "win32":  # on Windows the option would allow stealing
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def _own_adapters_on(port: int) -> list[psutil.Process]:
    if not _import_psutil():
        logger.warning("psutil not available, cannot look for our adapter")
        return []
    found = []
    for proc in psutil.process_iter():
        if proc.pid == os.getpid() or not is_own_adapter(proc):
            continue
        with contextlib.suppress(psutil.Error):
            if _adapter_port(proc.cmdline()) == port:
                found.append(proc)
    return found


def _kill_port_occupants(port: int) -> list[int]:
    """
    Stop OUR OAuth adapter on the port. Other processes never get a signal.
    Returns the pids that were stopped.
    """
    killed: list[int] = []
    for proc in _own_adapters_on(port):
        try:
            stop_process(proc, timeout=2)
            killed.append(proc.pid)
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            logger.warning("cannot stop our adapter pid=%s: access denied", proc.pid)
    return killed


def foreign_port_holder(port: int) -> bool:
    """True if the port is taken and none of our adapters is the one holding it."""
    return not _own_adapters_on(port) and _port_in_use(port)


def free_port_or_raise(port: int) -> None:
    _kill_port_occupants(port)
    deadline = time.monotonic() + 2
    while _port_in_use(port):
        if time.monotonic() > deadline:
            raise PortBusyError(
                f"port {port} is held by a process that is not our adapter; "
                "nothing was stopped, free the port and try again"
            )
        time.sleep(0.1)


# ─── Public helpers ────────────────────────────────────────────────────────────

_unreadable_reported: set[str] = set()


def _warn_unreadable(path: Path, error: Exception) -> None:
    """Warn once per file: the snapshot is polled every few seconds."""
    if str(path) not in _unreadable_reported:
        _unreadable_reported.add(str(path))
        logger.warning("Cannot read tunnel URL file %s: %s", path, error)


def _read_canonical_url() -> str | None:
    """Самый свежий URL из tunnel_urls/user-*.txt.

    Canonical store пишет только manager._save_tunnel_url и ничего
    его не удаляет (в отличие от flat-алиаса). Первая непустая строка.
    """
    try:
        cands = sorted(
            _URLS_DIR.glob("user-*.txt"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except Exception:
        return None
    for cand in cands:
        try:
            for line in cand.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    return line.strip()
        except (OSError, UnicodeDecodeError) as e:
            _warn_unreadable(cand, e)  # an older URL may be returned instead
    return None


def known_tunnel_hosts() -> set[str]:
    """Host names of our tunnels, running or not. Reads only, unlike read_snapshot()."""
    hosts: set[str] = set()
    for path in (_URL_FILE, *_URLS_DIR.glob("user-*.txt")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue  # no tunnel yet, or the file has just been replaced
        hosts.update(name for name in (urlsplit(line.strip()).hostname for line in lines) if name)
    return hosts


def get_tunnel_url() -> str | None:
    """Читает URL активного туннеля: flat-файл, иначе canonical store."""
    snap = read_snapshot()
    return snap.url


def get_tunnel_token() -> str | None:
    """Читает Bearer token туннеля."""
    try:
        from mnemostroma.integration.tunnel.token import get_tunnel_token as _get
        return _get()
    except Exception as e:
        logger.warning("tunnel_token read error: %s", e)
        return None
