# SPDX-License-Identifier: FSL-1.1-MIT
"""Mnemostroma cleanup module.

Provides a robust mechanism to terminate zombie and rogue processes without killing
the system tray or IDE processes. Supports both Linux and Windows platforms.
"""
import os
import subprocess
import sys
import time

# Stop order; also the order in which units are brought back.
_SYSTEMD_UNITS = (
    "mnemostroma.service",
    "mnemostroma-daemon.service",
    "mnemostroma-proxy.service",
    "mnemostroma-watchdog.service",
    "mnemostroma-ui.service",
    "mnemostroma-tunnel.service",
    "mnemostroma-serveo.service",
)
_UI_UNIT = "mnemostroma-ui.service"
# What a bare start_services() call brings up.
_DEFAULT_START_UNITS = (
    "mnemostroma-daemon.service",
    "mnemostroma-proxy.service",
    "mnemostroma-watchdog.service",
    "mnemostroma-ui.service",
    "mnemostroma-tunnel.service",
)


def restart_daemon_services() -> bool:
    """Restart the daemon. False if it could not be restarted.

    systemd handles the cascade via BindsTo/Wants in the unit files.
    Fallback for non-systemd: _cmd_off() + _cmd_on() (blocks caller thread up to ~60s).
    """
    import shutil
    if sys.platform != "win32" and shutil.which("systemctl"):
        try:
            res = subprocess.run(
                ["systemctl", "--user", "restart", "mnemostroma-daemon"],
                capture_output=True,
            )
        except Exception as e:
            print(f"systemctl restart failed: {e}")
            return False
        return res.returncode == 0
    # Non-systemd fallback
    from mnemostroma.cli.commands import _cmd_off, _cmd_on
    try:
        _cmd_off()
        time.sleep(1)
        _cmd_on()
    except SystemExit as e:  # the CLI reports a failed start this way
        return not e.code
    return True


def run_emergency_cleanup() -> bool:
    """``emergency_cleanup`` for the tray: in a unit of its own.

    A tray unit installed by an older release is bound to the daemon. Stopping the
    daemon ends the tray, and a cleanup running inside it would never start anything again.
    """
    import shutil
    if not sys.platform.startswith("linux") or not shutil.which("systemd-run"):
        return emergency_cleanup(True)
    try:
        res = subprocess.run(
            ["systemd-run", "--user", "--collect", "--quiet", "--wait",
             sys.executable, "-m", "mnemostroma.tools.cleanup"],
            capture_output=True, text=True, timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"Cleanup did not finish: {e}")
        return False
    if res.returncode != 0:
        print(f"Cleanup failed (exit {res.returncode}): {res.stderr.strip()}")
    return res.returncode == 0


def _systemctl(verb: str, unit: str, timeout: int) -> "subprocess.CompletedProcess[str] | None":
    """Run one ``systemctl --user`` command; None if it could not be run at all."""
    try:
        return subprocess.run(
            ["systemctl", "--user", verb, unit],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as e:
        print(f"Failed to {verb} service {unit}: {e}")
        return None


def active_units() -> tuple[list[str], bool]:
    """``(units running now, whether every state could be read)``."""
    active: list[str] = []
    all_read = True
    for unit in _SYSTEMD_UNITS:
        res = _systemctl("is-active", unit, timeout=5)
        state = res.stdout.strip() if res is not None else ""
        if not state:
            # No answer (e.g. no user bus): do not guess, the user may have stopped it.
            print(f"Cannot read the state of {unit}; it will not be started again.")
            all_read = False
        elif state in ("active", "activating", "reloading"):
            active.append(unit)
    return active, all_read


def stop_services(skip: tuple[str, ...] = ()) -> bool:
    """Stop all Mnemostroma services. False if a systemd unit could not be stopped."""
    ok = True
    if sys.platform == "win32":
        # Windows: Stop SCM service and tasks
        print("Stopping Windows services and scheduled tasks...")
        try:
            # Stop Windows Service
            subprocess.run(
                ["powershell", "-Command", "Stop-Service -Name mnemostroma-service -Force"],
                capture_output=True,
                timeout=5
            )
        except Exception as e:
            print(f"Failed to stop Windows Service: {e}")

        try:
            # End scheduled tasks
            subprocess.run(
                ["schtasks", "/End", "/TN", "Mnemostroma Daemon Watchdog"],
                capture_output=True,
                timeout=5
            )
            subprocess.run(
                ["schtasks", "/End", "/TN", "Mnemostroma Proxy Server"],
                capture_output=True,
                timeout=5
            )
        except Exception as e:
            print(f"Failed to end Windows scheduled tasks: {e}")
    else:
        # Linux: Stop systemd user units
        print("Stopping systemd user services...")
        for unit in _SYSTEMD_UNITS:
            if unit in skip:
                continue
            res = _systemctl("stop", unit, timeout=5)
            if res is None:
                ok = False
            elif res.returncode not in (0, 5):  # 5: the unit is not installed
                print(f"Failed to stop service {unit} (exit {res.returncode}): {res.stderr}")
                ok = False
    return ok


def start_services(units: list[str] | None = None) -> bool:
    """Start services again. False if any of them failed to start.

    ``units`` limits the systemd units to start (ignored on Windows).
    """
    if sys.platform == "win32":
        print("Starting Windows services...")
        try:
            # Try SCM service first
            res = subprocess.run(
                ["powershell", "-Command", "Start-Service -Name mnemostroma-service"],
                capture_output=True,
                timeout=10
            )
            if res.returncode == 0:
                print("Windows Service started successfully.")
                return True
        except Exception as e:
            print(f"Failed to start Windows Service: {e}")

        try:
            # Fallback to scheduled tasks
            res = subprocess.run(
                ["schtasks", "/Run", "/TN", "Mnemostroma Daemon Watchdog"],
                capture_output=True,
                timeout=5
            )
            if res.returncode != 0:
                print(f"Failed to run Windows scheduled tasks (exit {res.returncode}).")
                return False
            print("Scheduled tasks started.")
            return True
        except Exception as e:
            print(f"Failed to run Windows scheduled tasks: {e}")
            return False

    ok = True
    print("Starting systemd user services...")
    for unit in _DEFAULT_START_UNITS if units is None else units:
        res = _systemctl("start", unit, timeout=10)
        if res is None:
            ok = False
        elif res.returncode != 0:
            print(f"Failed to start service {unit} (exit {res.returncode}): {res.stderr}")
            ok = False
        else:
            print(f"Started {unit}")
    return ok


def emergency_cleanup(restart_services: bool = True) -> bool:
    """Terminate leftover Mnemostroma processes, sparing the tray and this process tree.

    Only processes that run Mnemostroma code on our data directory are touched.

    Args:
        restart_services: Whether to start again the services that were running before.

    Returns:
        False if a service could not be stopped or brought back.
    """
    try:
        import psutil

        from mnemostroma.core.proc_match import is_mnemostroma_cmdline, uses_our_home
    except ImportError:
        print("Error: 'psutil' is required for cleanup logic.")
        return False

    windows = sys.platform == "win32"
    # Must be read before anything is stopped.
    running, states_known = ([], True) if windows or not restart_services else active_units()

    # 1. Stop existing services. The tray unit stays: this code may be running inside it.
    ok = stop_services(skip=(_UI_UNIT,))

    # Give them a moment to stop
    time.sleep(1.0)

    # 2. Identify target processes and kill them
    protected = {os.getpid()} | {p.pid for p in psutil.Process().parents()}
    killed = 0
    errors = 0

    for p in psutil.process_iter(['pid', 'cmdline', 'name']):
        try:
            pid = p.info['pid']
            if pid in protected:
                continue

            cmdline = p.info['cmdline'] or []
            if not is_mnemostroma_cmdline(cmdline) or not uses_our_home(p):
                continue

            print(f"🗡️  Killing PID {pid}: {' '.join(cmdline)[:80]}...")
            p.terminate()
            try:
                p.wait(timeout=2)
            except psutil.TimeoutExpired:
                print(f"   ↳ Force killing PID {pid}...")
                p.kill()
            killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            errors += 1
        except Exception as e:
            print(f"Error handling PID {p.info.get('pid', '?')}: {e}")
            errors += 1

    print("\n--- Cleanup Summary ---")
    print(f"Terminated/Killed: {killed} processes.")
    if errors > 0:
        print(f"Access Denied/Errors: {errors}")

    # 3. Restart services if requested
    if restart_services:
        time.sleep(1.0)
        if not windows and not running:
            print("No running Mnemostroma units were found before cleanup; nothing restarted.")
        elif not start_services(None if windows else running):
            print("Service restart FAILED - see the messages above.")
            ok = False
        elif states_known:
            print("Services restarted successfully.")
    return ok and states_known


if __name__ == "__main__":
    sys.exit(0 if emergency_cleanup(True) else 1)
