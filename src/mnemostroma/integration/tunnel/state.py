# SPDX-License-Identifier: FSL-1.1-MIT
# tunnel/state.py — единственный читатель URL и token для всего UI слоя.
# Latency: <1ms (disk read).

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from enum import Enum
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger("mnemostroma.tunnel.state")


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
            pid_alive = _is_pid_alive(pid)
        except Exception:
            pid = None

    url: str | None = None
    if _URL_FILE.exists():
        try:
            raw = _URL_FILE.read_text(encoding="utf-8").strip()
            if raw:
                url = raw
        except Exception:
            pass

    if url is None:
        # Flat-алиас удалён (serveo-stop/cli-stop/stale-cleanup), а туннель
        # может быть жив (attach-mode): берём из canonical store.
        url = _read_canonical_url()

    if pid_alive and url:
        return TunnelSnapshot(TunnelState.ACTIVE, url, pid)

    if pid_alive:
        return TunnelSnapshot(TunnelState.STALE, None, pid)

    # PID-файл есть, процесс мёртв — реальный stale, чистим
    if pid_file_exists and not pid_alive:
        _cleanup_stale_files()
        return TunnelSnapshot(TunnelState.DEAD, None, None)

    # PID-файла нет, но URL есть — туннель стартует, не трогаем.
    # URL отдаём как есть: потребителям (трей, адаптеры) нужен адрес,
    # даже пока PID не записан (attach-mode вообще его не пишет сразу).
    if not pid_file_exists and url:
        return TunnelSnapshot(TunnelState.STALE, url, None)

    return TunnelSnapshot(TunnelState.DEAD, None, None)


def _cleanup_stale_files() -> None:
    for f in (_PID_FILE, _URL_FILE):
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass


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
            path.unlink(missing_ok=True)
        else:
            path.write_text(str(pid), encoding="utf-8")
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
    True только для туннельных процессов, которыми владеет Mnemostroma.

    Сравнение по одному имени процесса (`cloudflared`, `ssh`) удалено: оно
    убивало чужие туннели (cloudflared-ksg-gw.service ACP-A2A шлюза, системный
    cloudflared.service). Владение определяется по пути бинаря, cgroup или
    cmdline, а имя/роль — только как предварительный фильтр.
    """
    name_lower = (name or "").lower()
    exe_path = (exe or "").lower()

    is_cloudflared = (
        name_lower in _CLOUDFLARED_PROCESS_NAMES
        or (exe_path and os.path.basename(exe_path) in _CLOUDFLARED_PROCESS_NAMES)
    )
    is_adapter = "mcp_oauth_adapter" in cmdline or "mcpoauthadapter" in cmdline
    base_lower = str(_BASE).lower()
    is_own_serveo_ssh = name_lower == "ssh" and base_lower in cmdline

    if not (is_cloudflared or is_adapter or is_own_serveo_ssh):
        return False

    # OAuth-адаптер — всегда наш модуль
    if is_adapter:
        return True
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
    Убивает только СВОИ осиротевшие туннельные процессы: cloudflared из
    ~/.mnemostroma, mcp_oauth_adapter и serveo-ssh, запущенные Mnemostroma.

    Чужие туннели (системный cloudflared.service, cloudflared-ksg-gw.service
    ACP-A2A шлюза и любой cloudflared вне ~/.mnemostroma) не затрагиваются.
    Требует psutil.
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
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if not _is_own_tunnel_process(
                proc.info.get("name") or "",
                cmdline,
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
        try:
            proc = psutil.Process(pid)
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

    with contextlib.suppress(OSError):
        pid_file.unlink(missing_ok=True)
    return killed


# ─── Port occupant kill (освободить порт перед стартом) ──────────────────────

def _kill_via_lsof(port: int) -> list[int]:
    """macOS/Linux: lsof -ti :PORT | xargs kill."""
    killed: list[int] = []
    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            pids = [int(p) for p in result.stdout.strip().split()]
            for pid in pids:
                try:
                    os.kill(pid, 15)  # SIGTERM
                    killed.append(pid)
                except (OSError, ProcessLookupError):
                    pass
            time.sleep(1)
            for pid in pids:
                try:
                    os.kill(pid, 9)   # SIGKILL
                except (OSError, ProcessLookupError):
                    pass
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
        pass
    return killed


def _kill_via_fuser(port: int) -> list[int]:
    """Linux: fuser -k PORT/tcp."""
    killed: list[int] = []
    try:
        result = subprocess.run(
            ["fuser", "-k", f"{port}/tcp"],
            capture_output=True, timeout=5
        )
        if result.returncode == 0:
            killed.append(0)  # сигнал что убито
    except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
        pass
    return killed


def _kill_via_netstat(port: int) -> list[int]:
    """Windows: netstat -ano | findstr :PORT → taskkill."""
    killed: list[int] = []
    try:
        result = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.splitlines():
            if f":{port}" in line and "LISTENING" in line:
                parts = line.strip().split()
                if parts:
                    pid_str = parts[-1]
                    try:
                        pid = int(pid_str)
                        subprocess.run(
                            ["taskkill", "/F", "/PID", str(pid)],
                            capture_output=True, timeout=5
                        )
                        killed.append(pid)
                    except (ValueError, subprocess.TimeoutExpired):
                        pass
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return killed


def _kill_port_occupants(port: int) -> list[int]:
    """
    Убивает процессы, занимающие TCP-порт.
    Стратегия (по порядку):
      1. psutil.net_connections() — быстро, но может не быть прав
      2. os-specific fallback: lsof (macOS/Linux), fuser (Linux), netstat (Windows)
    Возвращает список убитых PID.
    """
    killed: list[int] = []

    # Попытка 1: psutil
    if _import_psutil():
        try:
            for conn in psutil.net_connections(kind="tcp"):
                if (conn.laddr and conn.laddr.port == port
                        and conn.status == "LISTEN"):
                    try:
                        proc = psutil.Process(conn.pid)
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except psutil.TimeoutExpired:
                            proc.kill()
                        killed.append(conn.pid)
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
            if killed:
                return killed
        except (psutil.AccessDenied, PermissionError):
            logger.debug("psutil.net_connections() denied, trying fallback")

    # Попытка 2: платформо-зависимые утилиты
    if sys.platform == "win32":
        killed = _kill_via_netstat(port)
    elif sys.platform == "darwin":
        killed = _kill_via_lsof(port)
    else:
        # Linux — пробуем fuser, затем lsof
        killed = _kill_via_fuser(port)
        if not killed:
            killed = _kill_via_lsof(port)

    return killed


# ─── Public helpers ────────────────────────────────────────────────────────────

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
        except Exception:
            continue
    return None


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
