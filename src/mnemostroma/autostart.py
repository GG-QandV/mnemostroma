# SPDX-License-Identifier: FSL-1.1-MIT
"""Autostart at login on macOS (launchd) and Windows (Task Scheduler).

Linux uses the systemd units in service_templates/.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

_MNEMO_DIR = Path.home() / ".mnemostroma"
_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
# In start order: the watchdog goes last, and stops first, or it would revive the others.
_SERVICES = {
    "daemon": ["mnemostroma", "run"],
    "direct": ["mnemostroma.integration.direct_line"],
    "proxy": ["mnemostroma.integration.http_proxy"],
    "watchdog": ["mnemostroma.watchdog"],
}
_EXIT_TIMEOUT_SEC = 40  # the daemon saves its queue first


def _run(*cmd: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 1, "", repr(e))


# ── macOS ─────────────────────────────────────────────────────────────

def _label(name: str) -> str:
    return f"com.mnemostroma.{name}"


def _plist(name: str) -> Path:
    return _AGENTS_DIR / f"{_label(name)}.plist"


def _target(name: str) -> str:
    return f"gui/{os.getuid()}/{_label(name)}"


def _agent(name: str) -> dict:
    log = str(_MNEMO_DIR / f"{name}.log")
    return {
        "Label": _label(name),
        "ProgramArguments": [sys.executable, "-m", *_SERVICES[name]],
        "WorkingDirectory": str(_MNEMO_DIR),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},  # after a crash, not after a clean stop
        "ExitTimeOut": _EXIT_TIMEOUT_SEC,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _loaded(name: str) -> bool:
    return _run("launchctl", "print", _target(name)).returncode == 0


def _start_agent(name: str) -> bool:
    if _loaded(name):
        return _run("launchctl", "kickstart", _target(name)).returncode == 0
    for _ in range(5):  # launchd refuses for a moment after a bootout
        result = _run("launchctl", "bootstrap", f"gui/{os.getuid()}", str(_plist(name)))
        if result.returncode == 0:
            return True
        time.sleep(1)
    print(f"  ⚠ {_label(name)}: {result.stderr.strip()}")
    return False


def _stop_agent(name: str) -> bool:
    if not _loaded(name):
        return True
    _run("launchctl", "bootout", _target(name))
    deadline = time.monotonic() + _EXIT_TIMEOUT_SEC + 5
    while _loaded(name):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.3)
    return True


# ── Windows ───────────────────────────────────────────────────────────

def _task(name: str) -> str:
    return f"Mnemostroma {name.capitalize()}"


def _register_script() -> str:
    """PowerShell that registers the tasks for the current user."""
    def quoted(text: str) -> str:
        return "'" + text.replace("'", "''") + "'"

    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name",
        "$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited",
        # The scheduler takes no restart interval under a minute.
        "$settings = New-ScheduledTaskSettingsSet -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1)"
        " -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries",
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user",
    ]
    for name, module in _SERVICES.items():
        log = _MNEMO_DIR / f"{name}.log"
        # cmd writes the log; with /s it removes just the outer pair of quotes.
        command = f'/s /c "set PYTHONUTF8=1&& "{sys.executable}" -m {" ".join(module)} >> "{log}" 2>&1"'
        lines += [
            f"$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument {quoted(command)}"
            f" -WorkingDirectory {quoted(str(_MNEMO_DIR))}",
            f"Register-ScheduledTask -TaskName {quoted(_task(name))} -Action $action -Trigger $trigger"
            " -Settings $settings -Principal $principal -Force | Out-Null",
        ]
    return "\n".join(lines) + "\n"


def _register_tasks() -> bool:
    script = _MNEMO_DIR / "register-tasks.ps1"
    script.write_text(_register_script(), encoding="utf-8-sig")  # PowerShell 5 needs the BOM
    try:
        result = _run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                      timeout=120)
    finally:
        script.unlink(missing_ok=True)
    if result.returncode != 0:
        print(f"  ⚠ Task Scheduler refused: {result.stderr.strip() or result.stdout.strip()}")
        print("    Run PowerShell as Administrator and repeat 'mnemostroma service install'.")
    return result.returncode == 0


def _stop_task(name: str) -> bool:
    """End the task and what it started: ending it alone may leave the Python process."""
    import psutil

    from mnemostroma.core.proc_match import runs_module, uses_our_home
    _run("schtasks", "/End", "/TN", _task(name))
    module = _SERVICES[name][0]
    ok = True
    for proc in psutil.process_iter(["cmdline"]):
        try:
            if runs_module(proc.info["cmdline"], module) and uses_our_home(proc):
                proc.kill()
        except psutil.NoSuchProcess:
            continue  # ended together with its parent
        except psutil.Error:
            ok = False
    return ok


# ── Both ──────────────────────────────────────────────────────────────

def installed() -> bool:
    if sys.platform == "darwin":
        return _plist("daemon").exists()
    if sys.platform == "win32":
        return _run("schtasks", "/Query", "/TN", _task("daemon")).returncode == 0
    return False


def install() -> bool:
    """Register the services for the current user. Does not start them."""
    _MNEMO_DIR.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        return _register_tasks()
    _AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    for name in _SERVICES:
        _plist(name).write_bytes(plistlib.dumps(_agent(name)))
        print(f"  ✓ Installed: {_plist(name)}")
    return True


def start() -> bool:
    if sys.platform == "darwin":
        return all([_start_agent(name) for name in _SERVICES if _plist(name).exists()])
    return all([_run("schtasks", "/Run", "/TN", _task(name)).returncode == 0 for name in _SERVICES])


def stop_helpers(kept: tuple[str, ...] = ()) -> bool:
    """Stop everything but the daemon and ``kept``."""
    stop = _stop_agent if sys.platform == "darwin" else _stop_task
    return all([stop(name) for name in reversed(_SERVICES) if name not in ("daemon", *kept)])


def stop_daemon() -> bool:
    """Make the service manager let go of the daemon; launchd also stops it cleanly.

    On Windows the daemon must have been asked to stop before: ending a task kills it.
    """
    if sys.platform == "darwin":
        return _stop_agent("daemon")
    _run("schtasks", "/End", "/TN", _task("daemon"))
    return True
