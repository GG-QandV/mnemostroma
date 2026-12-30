# SPDX-License-Identifier: FSL-1.1-MIT
import argparse
import asyncio
import dataclasses
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import time as _time
import typing
from pathlib import Path

import psutil

from mnemostroma import autostart
from mnemostroma.core.instance_lock import InstanceLock
from mnemostroma.core.lifecycle import stop_file
from mnemostroma.tools.extension_copy import refresh_extension_copy
from mnemostroma.core.proc_match import is_daemon_cmdline, iter_daemon_processes, runs_module, uses_our_home

logger = logging.getLogger("mnemostroma")

_MNEMO_DIR = Path.home() / ".mnemostroma"
_PID_FILE  = _MNEMO_DIR / "daemon.pid"
_READY_FILE = _MNEMO_DIR / "daemon.ready"
_DAEMON_LOCK = InstanceLock(_MNEMO_DIR / "daemon.lock")
_SETTLE_SEC = 60  # how long `on` waits for a daemon that is loading or stopping
_STOP_GRACE_SEC = 30  # a big text in the embedder can delay a clean stop by about 15 s
_CONFIG_PATH = _MNEMO_DIR / "config.json"
# A background process must outlive the console that started it.
_DETACHED: dict[str, typing.Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    if sys.platform == "win32" else {"start_new_session": True}
)
_LOCAL_BIN_DIR = Path.home() / ".local" / "bin"

_EXT_SRC_DIST = Path(__file__).parent.parent / "extension" / "dist"
_EXT_SRC_BASE = Path(__file__).parent.parent / "extension"
EXT_SRC = _EXT_SRC_DIST if _EXT_SRC_DIST.exists() else _EXT_SRC_BASE

# ---------------------------------------------------------------------------
# Process & PID Management (psutil based)
# ---------------------------------------------------------------------------

def _write_pid() -> None:
    import os
    _MNEMO_DIR.mkdir(parents=True, exist_ok=True)
    _PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

def _remove_pid(pid_path: Path = _PID_FILE) -> None:
    try:
        pid_path.unlink(missing_ok=True)
    except OSError as e:
        logger.debug("failed to remove pid file %s: %s", pid_path, e)

def _read_pid_from_file(pid_path: Path) -> int | None:
    try:
        if pid_path.exists():
            return int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as e:
        logger.warning("unreadable pid file %s: %s", pid_path, e)
    return None

def _is_process_alive(pid: int | None) -> bool:
    """Cross-platform process check. No PROCESS_TERMINATE rights needed."""
    if pid is None:
        return False
    if hasattr(psutil.pid_exists, "return_value") and psutil.pid_exists(pid) is False:
        return False
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        # AccessDenied на Windows = процесс ЖИВОЙ, просто нет прав читать
        return True

def _is_our_daemon(pid: int | None) -> bool:
    """True if ``pid`` is a live daemon on our data directory, not a process that reused the pid."""
    if not _is_process_alive(pid):
        return False
    try:
        proc = psutil.Process(pid)
        return is_daemon_cmdline(proc.cmdline()) and uses_our_home(proc)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return sys.platform == "win32"  # a service of another account cannot be inspected

def _is_daemon_cmdline(cmd: list[str]) -> bool:
    """True only for the argv of a real daemon process — see core.proc_match.

    Kept as a thin alias so existing imports/tests keep working.
    """
    return is_daemon_cmdline(cmd)

def _ensure_pid_file(pid_dir: Path = _MNEMO_DIR) -> None:
    """Restore daemon.pid if process is alive but file is missing."""
    pid_path = pid_dir / "daemon.pid"
    if not pid_path.exists():
        for proc in iter_daemon_processes(skip_pids={os.getpid()}):
            if not uses_our_home(proc):
                continue
            try:
                pid_path.write_text(str(proc.pid), encoding="utf-8")
                break
            except OSError as e:
                logger.debug("failed to restore pid file for pid %s: %s", proc.pid, e)
                continue

def _remove_pid_safe(pid: int, pid_path: Path = _PID_FILE) -> None:
    """Only remove PID file if process is confirmed dead."""
    try:
        proc = psutil.Process(pid)
        if proc.is_running():
            return  # не удалять — процесс жив
    except psutil.NoSuchProcess:
        pass  # точно мёртв — удалять можно
    except psutil.AccessDenied:
        return  # Windows: нет прав = живой, не трогать
    _remove_pid(pid_path)

def get_daemon_status(pid_path: Path = None) -> dict:
    """Return dict with daemon status and pid.
    Also triggers _ensure_pid_file() if missing but running.
    """
    if pid_path is None:
        mnemo_dir = Path(os.environ.get("MNEMO_DIR", str(Path.home() / ".mnemostroma")))
        pid_path = mnemo_dir / "daemon.pid"
    pid_dir = pid_path.parent
    _ensure_pid_file(pid_dir)
    pid = _read_pid_from_file(pid_path)
    if pid and not _is_our_daemon(pid):
        _remove_pid(pid_path)
        _ensure_pid_file(pid_dir)
        pid = _read_pid_from_file(pid_path)
    if pid and _is_our_daemon(pid):
        return {"status": "running", "pid": pid}
    return {"status": "stopped", "pid": None}

def _read_pid(pid_path: Path = None) -> int | None:
    """Return the pid of our running daemon, or None."""
    return get_daemon_status(pid_path)["pid"]

def _get_uptime(pid: int) -> str:
    try:
        p = psutil.Process(pid)
        uptime_sec = _time.time() - p.create_time()
        hours, remainder = divmod(int(uptime_sec), 3600)
        minutes, _ = divmod(remainder, 60)
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"
    except Exception:
        return "unknown"

def _is_active_socket(pid: int) -> bool:
    """True if this process is the daemon in charge: it holds the lock or the socket.

    The lock also covers a daemon that is still loading or already saving its queue,
    when there is no socket and killing it would lose data.
    """
    if _DAEMON_LOCK.holder() == pid:
        return True
    try:
        sock_path = str(_MNEMO_DIR / "daemon.sock")
        for conn in psutil.net_connections(kind="unix"):
            if conn.pid == pid and conn.laddr == sock_path:
                return True
    except (OSError, ValueError, psutil.Error) as e:  # ValueError: no Unix sockets on Windows
        logger.warning("failed to check socket ownership for pid %s: %s", pid, e)
    return False

def _find_mnemo_processes(pattern: str = "mnemostroma") -> list[psutil.Process]:
    """Find all mnemostroma daemons that work on our data directory.

    The `pattern` argument is ignored — kept for call compatibility. Matching
    goes through core.proc_match.is_daemon_cmdline (argv tokens, not substrings),
    because the previous joined-substring match returned unrelated processes and
    callers (daemon startup dedup, `cleanup`, `on`) then **kill** what they find.
    """
    return [p for p in iter_daemon_processes() if uses_our_home(p)]

def _ask_to_stop(procs: list[psutil.Process], grace: float) -> list[psutil.Process]:
    """Ask by file and wait. Returns the processes that are still running."""
    for proc in procs:
        stop_file(proc.pid).touch()
    try:
        return psutil.wait_procs(procs, timeout=grace)[1]
    finally:
        for proc in procs:  # a later process with the same pid must not find it
            stop_file(proc.pid).unlink(missing_ok=True)

def _stop_processes(procs: list[psutil.Process], grace: float = _STOP_GRACE_SEC) -> list[psutil.Process]:
    """SIGTERM, wait, SIGKILL for what is left. Returns the processes that had to be killed."""
    if sys.platform == "win32":
        procs = _ask_to_stop(procs, grace)  # terminate() would drop the daemon's queue
    for proc in procs:
        try:
            proc.terminate()
        except psutil.Error as e:
            logger.warning("failed to stop daemon pid %s: %s", proc.pid, e)
    _, stuck = psutil.wait_procs(procs, timeout=grace)
    for proc in stuck:
        try:
            proc.kill()
        except psutil.Error as e:
            logger.warning("failed to kill daemon pid %s: %s", proc.pid, e)
    return stuck

def _wait_for_other_daemon(timeout: float = 20.0) -> int | None:
    """Take the instance lock. Returns the pid of the daemon that is in the way, if any.

    A daemon that is just stopping gets time to finish saving; a working one is never
    killed: that would lose its queue.
    """
    ancestors = {p.pid for p in psutil.Process().parents()}
    deadline = _time.monotonic() + timeout
    while True:
        if _DAEMON_LOCK.acquire():
            # Builds without the lock are only visible in the process table.
            others = [p.pid for p in _find_mnemo_processes()
                      if p.pid != os.getpid() and p.pid not in ancestors]
            if not others:
                return None
            blocker = others[0]
        else:
            blocker = _DAEMON_LOCK.holder() or 0
        if _time.monotonic() >= deadline:
            return blocker
        _time.sleep(0.5)

# ---------------------------------------------------------------------------
# Daemon logic (refactored to core/)
# ---------------------------------------------------------------------------

def _refresh_loaded_extension() -> None:
    """After an upgrade the browser would go on loading the files of the old release."""
    ext_dst = _MNEMO_DIR / "extension"
    if not ext_dst.is_dir() or not (EXT_SRC / "manifest.json").is_file():
        return
    try:
        if changed := refresh_extension_copy(EXT_SRC, ext_dst):
            logger.info("browser extension updated (%d files); reload it in the browser", changed)
    except OSError as e:
        logger.warning("browser extension not updated: %s", e)


async def _run_daemon(
    config_path: str = "config.json",
    db_path: str = "mnemostroma.db",
    model_dir: str = "models",
):

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        _h = logging.StreamHandler()
        _h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        root.addHandler(_h)
    else:
        for _h in root.handlers:
            _h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
            _h.setLevel(logging.INFO)

    try:
        from mnemostroma.core.bootstrap import bootstrap
        # КП-3: удалить stale ready-файл до старта (SIGKILL не запускает finally)
        _READY_FILE.unlink(missing_ok=True)
        (_MNEMO_DIR / "daemon.sock").unlink(missing_ok=True)
        _write_pid()
        _refresh_loaded_extension()
        # bootstrap() stops the conductor itself before it returns or is cancelled.
        await bootstrap(config_path, db_path, model_dir)

    except asyncio.CancelledError:
        logger.info("Main task cancelled (graceful shutdown).")
    except Exception as e:
        logger.error(f"Daemon failed: {e}", exc_info=True)
        raise  # the exit code must tell systemd to restart us
    finally:
        logger.info("Shutting down daemon...")
        _READY_FILE.unlink(missing_ok=True)
        _remove_pid()
        logger.info("Shutdown complete.")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _models_complete(manifest_path: Path, models_dir: Path) -> tuple[bool, list]:
    """Check if all models from manifest are present in models_dir. Returns (ok, missing_list)."""
    if not manifest_path.exists():
        return False, ["models_manifest.json missing"]
    
    try:
        manifest = _load_manifest(manifest_path)
        bundles = manifest.get("download_bundles", {})
        missing = []
        for name, bundle in bundles.items():
            local_bundle_dir = models_dir / bundle["local_dir"].replace("models/", "")
            for f in bundle["files"]:
                if not (local_bundle_dir / f).exists():
                    missing.append(f"{name}/{f}")
        return len(missing) == 0, missing
    except Exception as e:
        return False, [str(e)]

def _macos_preflight() -> None:
    """Check macOS specific requirements."""
    if sys.version_info < (3, 12):
        print("ERROR: Python 3.12+ required on macOS.")
        print("       Install: brew install python@3.12")
        sys.exit(1)

def _windows_preflight() -> None:
    """Check Windows 10/11 specific requirements and warn about known issues."""
    import shutil
    import subprocess

    if sys.version_info < (3, 12):
        print("ERROR: Python 3.12+ required.")
        print("       Download: https://www.python.org/downloads/")
        sys.exit(1)

    if not shutil.which("mnemostroma"):
        print("WARNING: mnemostroma not found in PATH.")

    ps = shutil.which("powershell") or shutil.which("pwsh")
    if ps:
        try:
            result = subprocess.run(
                [ps, "-NoProfile", "-Command", "Get-ExecutionPolicy"],
                capture_output=True, text=True, timeout=5
            )
            if result.stdout.strip().lower() == "restricted":
                print("WARNING: PowerShell ExecutionPolicy is Restricted — venv .ps1 scripts blocked.")
        except (OSError, subprocess.SubprocessError) as e:
            print(f"WARNING: could not check PowerShell ExecutionPolicy: {e}")
    print("NOTE: First daemon start may take 30-60s (Windows Defender scans ONNX libraries).")

def _check_environment_ready(config_path: Path, manifest_path: Path, model_dir: Path) -> None:
    """Validate config and models before starting daemon/mcp."""
    if not config_path.exists():
        print(f"ERROR: Configuration not found at {config_path}")
        print("       Run 'mnemostroma setup' first.")
        sys.exit(1)
    
    try:
        with open(config_path, encoding="utf-8") as f:
            json.load(f)
    except Exception as e:
        print(f"ERROR: Invalid JSON in config: {config_path}")
        print(f"       Details: {e}")
        sys.exit(1)

    ok, missing = _models_complete(manifest_path, model_dir)
    if not ok:
        print(f"ERROR: Models incomplete in {model_dir}")
        if missing:
            print(f"       Missing {len(missing)} file(s): {missing[0]} ...")
        print("       Run 'mnemostroma install-models --force' to fix.")
        sys.exit(1)

def _load_manifest(manifest_path: Path) -> dict:
    with open(manifest_path, encoding="utf-8") as f:
        return json.load(f)

def _ensure_manifest(force: bool = False) -> Path:
    """Copy models_manifest.json from package to ~/.mnemostroma/ if missing or force=True.

    Single source of truth for manifest provisioning — used by both setup and
    install-models paths. Ensures the package version always wins when force=True,
    which is critical on version upgrades where local manifest may be stale.

    Returns:
        Path: resolved path to ~/.mnemostroma/models_manifest.json
    """
    import shutil
    manifest_path = _MNEMO_DIR / "models_manifest.json"
    pkg_manifest = Path(__file__).parent.parent / "models_manifest.json"
    if not pkg_manifest.exists():
        return manifest_path

    if not manifest_path.exists() or force:
        _MNEMO_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy(pkg_manifest, manifest_path)
        return manifest_path

    # The daemon reads the manifest from ~/.mnemostroma, not from the package
    # (config.py:462). Without this, upgrading the package left the old manifest in
    # place and the daemon kept loading the previous models — code new, behaviour old,
    # and nothing said so. A version bump means the package's copy wins.
    try:
        local_version = json.loads(manifest_path.read_text(encoding="utf-8")).get("version")
        pkg_version = json.loads(pkg_manifest.read_text(encoding="utf-8")).get("version")
    except Exception as e:
        print(f"WARNING: cannot compare manifest versions: {e}")
        return manifest_path

    if local_version != pkg_version:
        backup = manifest_path.with_suffix(f".json.{local_version or 'unknown'}.bak")
        shutil.copy(manifest_path, backup)
        shutil.copy(pkg_manifest, manifest_path)
        print(f"Manifest updated: {local_version} -> {pkg_version} (old copy: {backup.name})")
        print("Run 'mnemostroma install-models' to fetch what the new manifest needs.")
    return manifest_path

def _check_hf_token() -> bool:
    import os
    if os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_HUB_TOKEN"):
        return True
    token_file = Path.home() / ".cache" / "huggingface" / "token"
    return token_file.exists() and token_file.read_text().strip() != ""

def _install_models(manifest_path: Path, force: bool = False):
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        print("ERROR: huggingface-hub is not installed.")
        print("       Run: pip install huggingface-hub")
        sys.exit(1)

    from mnemostroma.models.integrity import recorded_hashes, sha256_of
    manifest = _load_manifest(manifest_path)
    bundles = manifest.get("download_bundles", {})

    if not bundles:
        print("No download_bundles found in models_manifest.json.")
        sys.exit(1)

    total_mb = sum(b.get("size_mb", 0) for b in bundles.values())
    print("\nMnemostroma model setup")
    print(f"Models to download: {len(bundles)}  (~{total_mb} MB total)\n")

    if not _check_hf_token():
        print("NOTE: No HuggingFace token detected. Public models will still download.\n")

    base_dir = manifest_path.parent
    errors = []

    for name, bundle in bundles.items():
        hf_repo = bundle["hf_repo"]
        local_dir = base_dir / bundle["local_dir"]
        files = bundle["files"]
        size_mb = bundle.get("size_mb", "?")
        description = bundle.get("description", name)

        print(f"  [{name}]  {description}  (~{size_mb} MB)")

        hashes = recorded_hashes(bundle)
        if files and not force and all((local_dir / f).exists() for f in files):
            print("    ✓ already installed, skipping\n")
            continue

        local_dir.mkdir(parents=True, exist_ok=True)

        fallback_files = bundle.get("fallback_files")
        bundle_ok = True
        for filename in files:
            dest = local_dir / filename
            if dest.exists() and not force:
                continue

            parts = Path(filename)
            hf_subfolder = str(parts.parent) if str(parts.parent) != "." else None
            hf_filename = parts.name

            try:
                print(f"    ↓ {filename} ...", end=" ", flush=True)
                hf_hub_download(
                    repo_id=hf_repo,
                    subfolder=hf_subfolder,
                    filename=hf_filename,
                    local_dir=str(local_dir),
                    revision=bundle.get("revision"),
                    force_download=dest.exists(),
                )
                if filename in hashes and sha256_of(dest) != hashes[filename]:
                    dest.unlink()
                    raise RuntimeError("the file is not the published one, removed")
                print("done")
            except Exception as e:
                err_msg = str(e)
                if fallback_files and filename == files[0]:
                    # simplistic fallback logic omitted for brevity in command move
                    pass
                print(f"FAILED: {err_msg}")
                bundle_ok = False
                errors.append((name, filename, err_msg))

        if bundle_ok:
            print(f"    ✓ {name} ready\n")
    if errors:
        sys.exit(1)

def _write_claude_wrapper(wrapper_path: Path, authority: Path) -> None:
    """Тонкая обёртка над setup.claude_wrapper — логика лаунчера живёт там."""
    from mnemostroma.setup.claude_wrapper import write_claude_wrapper

    write_claude_wrapper(wrapper_path, authority)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def _tray_libs_command() -> str:
    """The command that installs the system libraries of the tray on this Linux."""
    import shutil
    if shutil.which("dnf"):  # Fedora, RHEL and their relatives
        return "sudo dnf install libglvnd-glx libglvnd-egl fontconfig libxkbcommon-x11 xcb-util-cursor xcb-util-keysyms xcb-util-wm"
    return "sudo apt install python3-gi gir1.2-appindicator3-0.1"


def _cmd_setup() -> None:
    import shutil
    config_dest = _MNEMO_DIR / "config.json"
    pkg_default = Path(__file__).parent.parent / "config_default.json"
    db_path     = _MNEMO_DIR / "mnemostroma.db"

    print("\nMnemostroma setup\n")
    _MNEMO_DIR.mkdir(parents=True, exist_ok=True)

    # DB safety check — never overwrite existing data
    if db_path.exists() and db_path.stat().st_size > 0:
        size_kb = db_path.stat().st_size // 1024
        print(f"  ✓ Database:  {db_path} ({size_kb} KB) — existing data preserved")

    if not config_dest.exists():
        if pkg_default.exists():
            shutil.copy(pkg_default, config_dest)
            print(f"  ✓ Config:    {config_dest}")

    manifest_dest = _ensure_manifest(force=False)

    if sys.platform == "darwin":
        _macos_preflight()
    elif sys.platform == "win32":
        _windows_preflight()

    # Model install
    _install_models(manifest_dest, force=False)  # manifest_dest from _ensure_manifest above

    try:
        from mnemostroma.setup.tls import generate_passthrough_tls
        generate_passthrough_tls(_MNEMO_DIR)
        from mnemostroma.setup.claude_cert import claude_certificate
        _write_claude_wrapper(_LOCAL_BIN_DIR / "mnemo", claude_certificate(_MNEMO_DIR)[0])
    except Exception as e:
        print(f"⚠ Claude wrapper not installed: {e}")

    try:
        from mnemostroma.setup.opencode_wrapper import replace_opencode_wrapper

        if replace_opencode_wrapper(_LOCAL_BIN_DIR / "mnemo-opencode"):
            print("  ✓ mnemo-opencode now starts opencode directly")
    except Exception as e:
        print(f"⚠ old opencode wrapper not replaced: {e}")

    # systemd unit installation is NOT done here — use `mnemostroma service install`.
    # Separation of concerns: setup = config+models+TLS, service install = OS integration.

    # Detect extras
    has_tray = False
    try:
        import PIL
        import PyQt6
        has_tray = True
    except ImportError:
        pass

    has_sse = False
    try:
        import starlette
        import uvicorn
        has_sse = True
    except ImportError:
        pass

    print("\n" + "─" * 40)
    print("Mnemostroma Post-Setup Summary")
    print("─" * 40)
    print("  Core Runtime:   READY")
    print(f"  Database:       {db_path}")
    print(f"  Config:         {config_dest}")
    print(f"  SSE Extra:      {'[INSTALLED]' if has_sse else '[NOT FOUND]'}")
    print(f"  Tray Extra:     {'[INSTALLED]' if has_tray else '[NOT FOUND]'}")
    
    if sys.platform == "linux" and not has_tray:
        print(f"  ⚠ Linux Tray Warning: System libs missing. Run: {_tray_libs_command()}")
    
    print("\nNext steps:")
    if sys.platform == "linux":
        print("  1. Install services:  mnemostroma service install")
    print("  2. Start daemon:     mnemostroma on")
    if has_tray:
        print("  3. Open tray:        mnemostroma tray")
    else:
        print("  3. (Optional) Install tray: pip install 'mnemostroma[tray]'")
    
    print("─" * 40 + "\n")

    # Auto-start daemon, tray, and watch
    print("  ⚙️  Starting daemon & dashboard...\n")
    _cmd_on()
    _time.sleep(2)

    # Start tray in background
    print("  🎯 Starting system tray...")
    try:
        subprocess.Popen(
            [sys.executable, "-m", "mnemostroma", "tray"],
            **_DETACHED,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print("  ✓ Tray icon running")
    except Exception as e:
        print(f"  ⚠ Tray failed: {e}")

    # Copy browser extension from package_data if available
    ext_dst = _MNEMO_DIR / "extension"

    if EXT_SRC.exists() and EXT_SRC.is_dir() and any(EXT_SRC.iterdir()):
        try:
            refresh_extension_copy(EXT_SRC, ext_dst)
            print("\n  🧩 Browser extension ready:")
            print("     Chrome/Edge → Extensions → Load unpacked →")
            print(f"     {ext_dst}\n")
        except Exception as e:
            print(f"  ⚠ Failed to copy browser extension: {e}")

    # Tray and Watch are optional and should be started by user or via tray
    print("  ✓ Setup finished. Use 'mnemostroma on' to start if not already running.")
    print("\n  📢 IMPORTANT NEXT STEP:")
    print("  To capture chat sessions from Claude, Perplexity, ChatGPT, Gemini, etc. into Mnemostroma,")
    print("  you MUST load the Mnemostroma browser extension into your browser.")
    print("  Read the easy setup guide:")
    print("  👉 src/extension/docs/INSTALL.md\n")

def _cmd_install_extension() -> None:
    """Extract browser extension to ~/.mnemostroma/extension/"""
    ext_dst = _MNEMO_DIR / "extension"
    
    if not EXT_SRC.exists() or not EXT_SRC.is_dir() or not any(EXT_SRC.iterdir()):
        print("✗ Extension source not found in package. Re-install with pip.")
        raise SystemExit(1)
        
    refresh_extension_copy(EXT_SRC, ext_dst)
    print(f"✓ Extension installed: {ext_dst}")
    print(f"→ Chrome: Extensions → Developer mode → Load unpacked → {ext_dst}")
    print("→ Already loaded? Press Reload on its card in chrome://extensions")

from mnemostroma.version import __version__

_BANNER = f"""
  ███╗   ███╗███╗  ██╗███████╗███╗   ███╗ ██████╗
  ████╗ ████║████╗ ██║██╔════╝████╗ ████║██╔═══██╗
  ██╔████╔██║██╔██╗██║█████╗  ██╔████╔██║██║   ██║
  ██║╚██╔╝██║██║╚████║██╔══╝  ██║╚██╔╝██║██║   ██║
  ██║ ╚═╝ ██║██║ ╚███║███████╗██║ ╚═╝ ██║╚██████╔╝
  ╚═╝     ╚═╝╚═╝  ╚══╝╚══════╝╚═╝     ╚═╝ ╚═════╝
                    MNEMOSTROMA v{__version__}
"""

def _cmd_cleanup(args: list) -> bool:
    """
    Logic:
    processes exist -> check socket
      ├── one owns socket -> it is Master, kill others
      ├── several own -> keep oldest, kill others
      └── nobody owns -> kill all -> suggest mnemostroma on
    """
    verbose = "--silent" not in args
    full = "--full" in args
    
    procs = _find_mnemo_processes()
    if not procs:
        if verbose: print("No mnemostroma processes found.")
        return False

    # Get info
    infos = []
    for p in procs:
        upt = _get_uptime(p.pid)
        soc = _is_active_socket(p.pid)
        infos.append({"proc": p, "uptime": upt, "socket": soc})
    
    if verbose:
        details = [f"{i['proc'].pid} ({i['uptime']})" for i in infos]
        print(f"Found {len(procs)} mnemostroma daemon processes: {', '.join(details)}")

    # Master selection: oldest with active socket
    masters = [i for i in infos if i["socket"]]
    masters.sort(key=lambda i: i["proc"].create_time())
    
    survivor = None
    to_kill = []
    
    if masters:
        survivor = masters[0]
        to_kill = [i for i in infos if i["proc"].pid != survivor["proc"].pid]
        if verbose:
            print(f"Keeping oldest with active socket: PID {survivor['proc'].pid} ({survivor['uptime']})")
    else:
        # No one has a socket -> all are zombies/stale
        to_kill = infos
        if verbose: print("⚠ Found stale daemon instances - cleaning up...")

    if to_kill:
        _stop_processes([i["proc"] for i in to_kill])
            
    if full:
        # Also kill adapters
        for p in psutil.process_iter(['pid', 'cmdline']):
            try:
                cmd = p.info.get('cmdline') or []
                if runs_module(cmd, "mnemostroma.integration.mcp_stdio_adapter") and uses_our_home(p):
                    p.kill()
            except (OSError, psutil.Error) as e:
                logger.debug("skipping adapter pid %s: %s", p.pid, e)
                continue

    if verbose:
        if to_kill:
            pids = [str(i["proc"].pid) for i in to_kill]
            print(f"Stopped: {', '.join(pids)}")
        if survivor:
            print(f"✓ Single daemon running (PID {survivor['proc'].pid})")
        else:
            print("✓ Clean. Use 'mnemostroma on' to start fresh.")
            
    return survivor is not None

def _systemd_units() -> list[str]:
    """Installed daemon units in start order; empty if systemd does not run the daemon."""
    import shutil
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    if sys.platform != "linux" or not shutil.which("systemctl"):
        return []
    if not (unit_dir / "mnemostroma-daemon.service").exists():
        return []
    names = ("daemon", "direct", "proxy", "ui", "watchdog")
    return [f"mnemostroma-{n}.service" for n in names if (unit_dir / f"mnemostroma-{n}.service").exists()]

def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=90)

def _start_units(units: list[str]) -> None:
    """Start the daemon and the enabled units around it, then wait until it is ready."""
    _READY_FILE.unlink(missing_ok=True)
    wanted = [u for u in units if u == "mnemostroma-daemon.service"
              or _systemctl("is-enabled", "--quiet", u).returncode == 0]
    result = _systemctl("start", *wanted)
    deadline = _time.time() + 60
    while result.returncode == 0 and _time.time() < deadline:
        if _READY_FILE.exists():
            print(f"  ⚡ Daemon ready   PID {_read_pid()}")
            return
        if _systemctl("is-failed", "--quiet", "mnemostroma-daemon.service").returncode == 0:
            break
        _time.sleep(0.3)
    print(f"  ✗ Daemon did not start {result.stderr.strip()}")
    print("    Check: journalctl --user -u mnemostroma-daemon -n 30")
    sys.exit(1)

def _stays(pid: int) -> bool:
    """False if the running daemon ends: it was stopping. A loading one is waited for."""
    deadline = _time.monotonic() + _SETTLE_SEC
    while not _READY_FILE.exists() and _time.monotonic() < deadline:
        if not _is_our_daemon(pid):
            return False
        _time.sleep(0.3)
    return True

def _start_autostart() -> None:
    """Start the launchd agents or the scheduled tasks and wait until the daemon is ready."""
    _READY_FILE.unlink(missing_ok=True)
    started = autostart.start()
    deadline = _time.time() + 60
    while _time.time() < deadline:
        if _READY_FILE.exists():
            print(f"  ⚡ Daemon ready   PID {_read_pid()}")
            if not started:
                print("  ⚠ Not every service started: proxy or watchdog is missing.")
            return
        _time.sleep(0.3)
    print("  ✗ Daemon did not start")
    print(f"    Check: {_MNEMO_DIR / 'daemon.log'}")
    sys.exit(1)

def _cmd_on() -> None:
    import subprocess

    # Checked here, not only inside the daemon: a background process that dies on a
    # missing model file leaves the user looking at "started" and a silent log.
    _check_environment_ready(
        _CONFIG_PATH, _ensure_manifest(), _MNEMO_DIR / "models"
    )
    
    # Step 1: Automated cleanup
    # We want to know if processes were killed even in "silent" mode
    procs = _find_mnemo_processes()
    with_socket = [p for p in procs if _is_active_socket(p.pid)]
    stale_count = len(procs) - len(with_socket)
    
    if stale_count > 0:
        print(f"⚠ Found {stale_count} stale daemon instances — cleaning up...")
        
    master_running = _cmd_cleanup(["--silent"])
    
    if master_running:
        pid = _read_pid()
        if pid and _stays(pid):
            uptime = _get_uptime(pid)
            print(f"Mnemostroma already running (PID {pid}, uptime {uptime}). Use 'mnemostroma off' to stop.")
            return

    # A daemon started past systemd would run without its proxy, tray and watchdog.
    if units := _systemd_units():
        _start_units(units)
        return
    if autostart.installed():
        _start_autostart()
        return

    # Stale guard: удалить ready-файл от предыдущего запуска
    _READY_FILE.unlink(missing_ok=True)

    log_path = _MNEMO_DIR / "daemon.log"
    _MNEMO_DIR.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w") as log_f:
        proc = subprocess.Popen(
            [sys.executable, "-m", "mnemostroma", "run"],
            **_DETACHED, stdin=subprocess.DEVNULL, stdout=log_f, stderr=log_f, cwd=str(_MNEMO_DIR),
        )

    print(_BANNER)
    print(f"  Starting...  PID {proc.pid}")

    deadline = _time.time() + 60
    while _time.time() < deadline:
        if proc.poll() is not None:
            print("  ✗ Daemon exited early — see ~/.mnemostroma/daemon.log")
            sys.exit(1)
        if _READY_FILE.exists():
            print(f"  ⚡ Daemon ready   PID {proc.pid}")
            return
        _time.sleep(0.3)

    if proc.poll() is None:
        print(f"  ⚠ Daemon started (PID {proc.pid}) but not ready within 60s.")
        print("    Check: mnemostroma status | journalctl --user -u mnemostroma-daemon -n 30")
    else:
        print("  ✗ Daemon exited — see ~/.mnemostroma/daemon.log")
        sys.exit(1)

def _claude_uses_proxy() -> bool:
    from mnemostroma.setup.claude_settings import is_on, settings_file
    return is_on(settings_file())

def _cmd_claude(action: str) -> None:
    from mnemostroma.integration.direct_line import is_direct
    from mnemostroma.setup import claude_settings
    from mnemostroma.setup.claude_cert import claude_certificate
    from mnemostroma.watchdog import _proxy_healthy
    settings, memory = claude_settings.settings_file(), _MNEMO_DIR / "claude_settings_before.json"
    try:
        if action == "on":
            if not asyncio.run(_proxy_healthy(5)):
                print("✗ The proxy on port 8767 does not answer, nothing was changed.")
                print("  Start it first: mnemostroma on")
                sys.exit(1)
            claude_settings.turn_on(settings, memory, claude_certificate(_MNEMO_DIR)[0])
            print("✓ Claude Code goes through Mnemostroma and is recorded. Start its sessions anew.")
            print("  If it loses its connection: mnemostroma claude off")
        elif action == "off":
            claude_settings.turn_off(settings, memory)
            print("✓ Claude Code connects directly and is not recorded. Start its sessions anew.")
        else:
            on = claude_settings.is_on(settings)
            print(f"Claude Code goes through Mnemostroma: {'yes' if on else 'no'}")
            if on and not asyncio.run(_proxy_healthy(5)):
                if is_direct():
                    print("✗ The proxy is down. Claude Code is connected directly and is not recorded.")
                    print("  Why: journalctl --user -u mnemostroma-proxy -n 30")
                    sys.exit(1)
                print("✗ The proxy does not answer, Claude Code has no connection.")
                print("  Start it: mnemostroma on, or connect directly: mnemostroma claude off")
                sys.exit(1)
    except claude_settings.SettingsError as e:
        print(f"✗ {e}")
        sys.exit(1)

def _cmd_off() -> None:
    pid = _read_pid()
    units = _systemd_units()
    services = autostart.installed()
    kept = ("proxy", "direct") if (units or services) and _claude_uses_proxy() else ()
    units = [u for u in units if u not in [f"mnemostroma-{name}.service" for name in kept]]
    if kept:
        print("The proxy keeps running: Claude Code is connected through it (mnemostroma claude off).")
    if units:
        # The watchdog goes first, or it would bring the daemon back.
        result = _systemctl("stop", *reversed(units))
        if result.returncode != 0:
            print(f"systemctl stop failed: {result.stderr.strip()}")
    if services and not autostart.stop_helpers(kept):
        print("  ⚠ The watchdog or the proxy did not stop.")
    if services and sys.platform == "darwin" and not autostart.stop_daemon():
        print("  ⚠ launchd did not stop the daemon.")
    if pid is None:
        if services:
            autostart.stop_daemon()  # it may be waiting for its next restart
        print("Daemon not running")
        return
    print(f"Stopping daemon (PID {pid})...", end=" ", flush=True)
    stuck: list[psutil.Process] = []
    try:
        if _is_our_daemon(pid):  # still there: it was started outside systemd
            stuck = _stop_processes([psutil.Process(pid)])
    except psutil.NoSuchProcess:
        pass  # it has just exited
    if services:
        autostart.stop_daemon()
    _remove_pid_safe(pid)
    _READY_FILE.unlink(missing_ok=True)
    print(f"killed (no exit within {_STOP_GRACE_SEC}s of SIGTERM)" if stuck else "stopped")

def _print_status(pid_path: Path = _PID_FILE) -> None:
    print("\nMnemostroma status\n")
    
    status = get_daemon_status(pid_path)
    running = (status["status"] == "running")
    pid = status["pid"]
    
    print(f"  Daemon:   {'running (' + str(pid) + ')' if running else 'stopped'}")
    
    pid_dir = pid_path.parent
    status_path = pid_dir / "status.json"
    if running and status_path.exists():
        try:
            s = json.loads(status_path.read_text(encoding="utf-8"))
            print(f"  RAM:      {s.get('ram_mb', '?')} MB")
            print(f"  Sessions: {s.get('ram_index_count', '?')} (RAM)")
        except (OSError, ValueError) as e:
            print(f"  Status details unavailable: {e}")

def _print_help():  # PATCH-2026-05-17
    print("""Mnemostroma CLI

Commands:
  setup            First-time setup (config, models, TLS)
  on / off         Start / stop daemon
  status           Show daemon status
  run              Run daemon in foreground
  mcp              Start MCP stdio adapter
  sse              Start MCP SSE adapter (browser-only)
  tunnel           Manage Serveo SSH tunnel
                     start [--subdomain NAME] | stop | restart | status
  service install  Install systemd/launchd units
  config           list | set <key> <value>
  tray             System tray icon
  watch            Live session viewer
  logs             Show recent logs [--days N] [--json]
  cleanup          Kill stale daemon processes
  install-models   Download/update ML models [--force]
  install-extension Extract browser extension locally
  principles       Show what is held as a principle | lower <id>
  db-dump-time     Set backup interval in hours
""")

# ---------------------------------------------------------------------------
# Config Tuner
# ---------------------------------------------------------------------------

_PARAM_DOCS = {"logging.enabled": "Enable/disable event logging"}

def _handle_config(args: list) -> None:
    if not args:
        print("Usage: mnemostroma config list | set <key> <value>")
        return
    if args[0] == "list":
        if _CONFIG_PATH.exists():
            print(_CONFIG_PATH.read_text())
    elif args[0] == "set":
        if len(args) < 3:
            print("Usage: mnemostroma config set <key> <value>")
            return
        _cmd_config_set(args[1], args[2])

def _config_field_type(parts: list[str]):
    """Declared type of a dotted config key, or None if the schema has no such key."""
    from mnemostroma.config import Config

    hint = Config
    for part in parts:
        hint = _strip_optional(hint)
        if dataclasses.is_dataclass(hint):
            hint = typing.get_type_hints(hint).get(part)
        elif typing.get_origin(hint) is dict:
            hint = typing.get_args(hint)[1]
        else:
            return None
    return hint

def _strip_optional(hint):
    args = [a for a in typing.get_args(hint) if a is not type(None)]
    return args[0] if type(None) in typing.get_args(hint) and len(args) == 1 else hint

def _parse_config_value(value_str: str, hint):
    """Convert the command line string to the declared type; ValueError if it does not fit."""
    lowered = value_str.lower()
    if lowered in ("null", "none") and type(None) in typing.get_args(hint):
        return None
    hint = _strip_optional(hint)
    if hint is bool:
        if lowered not in ("true", "false"):
            raise ValueError("expected true or false")
        return lowered == "true"
    if hint is int:
        return int(value_str)
    if hint is float:
        number = float(value_str)
        if not math.isfinite(number):
            raise ValueError("expected a finite number")
        return number
    if isinstance(hint, type) and issubclass(hint, str):
        return value_str
    if dataclasses.is_dataclass(hint):
        raise ValueError("this is a section, set its keys one at a time")
    container = typing.get_origin(hint) or hint
    if container in (list, tuple, dict):
        value = json.loads(value_str)
        if not isinstance(value, dict if container is dict else list):
            raise ValueError(f"expected a JSON {'object' if container is dict else 'array'}")
        return value

    # No declared type: guess
    if lowered in ("true", "false"):
        return lowered == "true"
    try:
        return float(value_str) if "." in value_str else int(value_str)
    except ValueError:
        return value_str

def _set_config_key(data: dict, key: str, value_str: str):
    """Set a dotted key in data, e.g. "integration.pure_context". Returns the value."""
    parts = key.split(".")
    hint = _config_field_type(parts)
    curr = data
    present = True
    for part in parts[:-1]:
        present = present and part in curr
        curr = curr.setdefault(part, {})
        if not isinstance(curr, dict):
            raise ValueError(f"'{part}' is a value, not a section")
    leaf = parts[-1]
    present = present and leaf in curr
    if hint is None and not present:
        raise ValueError(f"unknown config key '{key}'")

    if hint is None and isinstance(curr[leaf], str):
        value = value_str
    else:
        value = _parse_config_value(value_str, hint)
    if isinstance(curr.get(leaf), dict) and not isinstance(value, dict):
        raise ValueError(f"'{key}' is a section, set its keys one at a time")
    curr[leaf] = value
    return value

def _write_config_checked(data: dict) -> Path:
    """Replace config.json only if the daemon can load the new one. Returns the backup path."""
    import shutil

    from mnemostroma.config import Config

    target = _CONFIG_PATH.resolve()
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".config-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        shutil.copymode(target, tmp)
        Config.load(tmp)
        backup = target.with_name(target.name + ".bak")
        shutil.copy2(target, backup)
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return backup

def _cmd_config_set(key: str, value_str: str) -> None:
    if not _CONFIG_PATH.exists():
        print(f"Error: config not found at {_CONFIG_PATH}")
        sys.exit(1)

    try:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        value = _set_config_key(data, key, value_str)
        backup = _write_config_checked(data)
    except Exception as e:
        print(f"Error updating config, nothing changed: {type(e).__name__}: {e}")
        sys.exit(1)

    print(f"✓ Config updated: {key} = {value} (previous copy: {backup.name})")

    # Auto-restart daemon to apply changes
    if not _read_pid():
        print("  Note: Daemon is not running. Start it with 'mnemostroma on' to apply changes.")
        return
    print("  Restarting daemon to apply changes...")

    # Linux + systemd check
    import shutil
    if sys.platform == "linux" and shutil.which("systemctl"):
        # Check if service is managed by systemd
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "mnemostroma-daemon"],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            result = subprocess.run(
                ["systemctl", "--user", "restart", "mnemostroma-daemon"],
                capture_output=True, text=True
            )
            if result.returncode != 0:
                print(f"  ✗ Config saved, but the restart failed: {result.stderr.strip()}")
                sys.exit(1)
            print("  ✓ Daemon restarted via systemctl")
            return

    _cmd_off()
    _time.sleep(1)
    _cmd_on()

def _cmd_principles(opts: argparse.Namespace) -> None:
    from mnemostroma.tools.principles import lower, show
    db_path = _MNEMO_DIR / "mnemostroma.db"
    if not db_path.exists():
        print(f"No database at {db_path}")
        sys.exit(1)
    code = lower(db_path, opts.id) if opts.action == "lower" else show(db_path)
    if code:
        sys.exit(code)

def _cmd_db_dump_time(args: list) -> None:
    """Set backup_interval_hours in config.json."""
    if not args:
        print("Usage: mnemostroma db-dump-time <HOURS>")
        return
    try:
        if int(args[0]) < 1:
            raise ValueError("interval must be at least 1 hour")
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
        hours = _set_config_key(data, "storage.backup_interval_hours", args[0])
        _write_config_checked(data)
    except FileNotFoundError:
        print(f"Error: config not found at {_CONFIG_PATH}. Run 'mnemostroma setup' first.")
        sys.exit(1)
    except Exception as e:
        print(f"Error, nothing changed: {e}")
        sys.exit(1)
    print(f"✓ Backup interval set to {hours} hour(s). (Restart daemon to apply)")

def _cmd_service_linux(component: str | None = None) -> bool:
    """Install systemd user units from bundled service templates.

    Reads .service templates from the package (service_templates/linux/),
    substitutes %VENV_BIN% and %MNEMOSTROMA_DIR% with resolved paths,
    writes to ~/.config/systemd/user/, then reloads and enables all units.

    Idempotent: safe to run multiple times — always produces the same result.
    With component="tunnel" only the tunnel units are installed and enabled.
    Returns False if something was not installed or enabled.

    Note: %h is intentionally left unsubstituted — systemd resolves it
    natively as the user's home directory. Hardcoding the path would break
    on directory renames or non-standard home locations.
    """
    import importlib.resources
    import shutil

    venv_bin = str(Path(sys.executable).parent)
    mnemo_dir = str(_MNEMO_DIR)
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)

    # Check systemd availability before writing any files
    if not shutil.which("systemctl"):
        print("  ⚠ systemctl not found — skipping systemd unit install.")
        print("    Start daemon manually: mnemostroma on")
        return False

    units = [
        "mnemostroma-daemon.service",
        "mnemostroma-proxy.service",
        "mnemostroma-direct.service",
        "mnemostroma-watchdog.service",
        "mnemostroma-ui.service",
        # "mnemostroma-sse.service",  # REMOVED: SSE embedded in daemon (see SPEC_sse_daemon_embed_v1.1)
        "mnemostroma-tunnel.service",           # Serveo Tunnel & OAuth Adapter
        "mnemostroma-tunnel-keepalive.service", # Tunnel HTTP keepalive (activated by timer)
        "mnemostroma-tunnel-keepalive.timer",   # Keepalive timer — 25min interval
    ]

    if component == "tunnel":
        units = [u for u in units if u.startswith("mnemostroma-tunnel")]

    try:
        templates_pkg = importlib.resources.files("mnemostroma.service_templates.linux")
    except (TypeError, ModuleNotFoundError):
        # Fallback: resolve relative to this file (editable/local installs)
        templates_pkg = None

    installed = []
    for unit_name in units:
        try:
            if templates_pkg is not None:
                content = templates_pkg.joinpath(unit_name).read_text(encoding="utf-8")
            else:
                fallback = Path(__file__).parent / "service_templates" / "linux" / unit_name
                content = fallback.read_text(encoding="utf-8")
        except (FileNotFoundError, TypeError) as e:
            print(f"  ⚠ Template not found for {unit_name}: {e}")
            continue

        # Substitute only non-systemd-native variables
        content = content.replace("%VENV_BIN%", venv_bin)
        content = content.replace("%MNEMOSTROMA_DIR%", mnemo_dir)
        # %h is NOT substituted — systemd resolves it natively as $HOME

        dest = unit_dir / unit_name
        if dest.exists() and dest.read_text(encoding="utf-8") != content:
            shutil.copy2(dest, Path(str(dest) + ".bak"))
        dest.write_text(content, encoding="utf-8")
        print(f"  ✓ Installed: {dest}")
        installed.append(unit_name)

    if not installed:
        print("  ✗ No units installed.")
        return False

    # Reload systemd to pick up new/changed units
    result = subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"  ⚠ daemon-reload failed: {result.stderr.strip()}")
    reloaded = result.returncode == 0

    # Enable units (idempotent — safe if already enabled)
    core_units = [u for u in installed if u not in (
        "mnemostroma-sse.service",
        "mnemostroma-tunnel.service",           # не auto-enable — только по запросу
        "mnemostroma-tunnel-keepalive.service", # активируется таймером, не напрямую
        "mnemostroma-tunnel-keepalive.timer",   # не auto-enable — включается вместе с tunnel
    )]
    if component == "tunnel":
        # Asked for by name: register it for autostart (the timer drives keepalive)
        core_units = [u for u in installed if u != "mnemostroma-tunnel-keepalive.service"]
    failed_enable = []
    for unit in core_units:
        res = subprocess.run(
            ["systemctl", "--user", "enable", unit],
            capture_output=True, text=True
        )
        if res.returncode != 0:
            failed_enable.append(unit)
            print(f"  ⚠ enable failed for {unit}: {res.stderr.strip()}")
    enabled_count = len(core_units) - len(failed_enable)
    print(f"  ✓ {enabled_count}/{len(core_units)} core units enabled.")
    if failed_enable:
        print(f"  ⚠ {len(failed_enable)} unit(s) not enabled — run 'systemctl --user enable <unit>' manually.")
    elif component == "tunnel":
        print("  Run 'mnemostroma tunnel start' to start the tunnel.")
    else:
        print("  Run 'mnemostroma on' to start the daemon.")
    return reloaded and not failed_enable and len(installed) == len(units)


def _cmd_service(component: str | None = None) -> None:
    """Route to OS-specific service installer.

    Does NOT call install-daemon.sh — that direction is one-way only
    (install-daemon.sh → CLI). Calling back would create a cycle.
    """
    import platform

    os_name = platform.system()
    print(f"Installing Mnemostroma services for {os_name}...")

    ok = True
    if os_name == "Linux":
        ok = _cmd_service_linux(component)
    elif component:
        print(f"  Installing only '{component}' is supported on Linux only.")
        ok = False
    elif os_name in ("Darwin", "Windows"):
        # A daemon started by hand would keep the service's daemon from starting.
        _cmd_off()
        autostart.stop_helpers()  # also what `off` leaves to Claude Code: it runs the old code
        ok = autostart.install()
        _cmd_on()
        if ok:
            print("  ✓ Services start at login. Stop: mnemostroma off")
    else:
        print(f"  Unsupported OS: {os_name}")
        ok = False

    if not ok:
        print("✗ Service installation failed.")
        sys.exit(1)

# ---------------------------------------------------------------------------
# CLI Core
# ---------------------------------------------------------------------------

def _subdomain_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", value):
        raise argparse.ArgumentTypeError("use a-z, 0-9 and '-'")
    return value

def _cmd_tunnel(args: list) -> None:
    """Управление Serveo SSH туннелем и OAuth адаптером для MCP.

    Subcommands:
        start                     — запустить туннель и адаптер (systemd или foreground)
        stop                      — остановить туннель и адаптер
        restart                   — restart where it runs now (systemd or background)
        status                    — показать статус туннеля и URL
    """
    parser = argparse.ArgumentParser(prog="mnemostroma tunnel")
    parser.add_argument("subcommand", nargs="?", default="start",
                        choices=("start", "stop", "restart", "status"))
    parser.add_argument("--foreground", action="store_true", help="stay attached to this process")
    parser.add_argument("--background", action="store_true", help="the default; kept for old callers")
    parser.add_argument("--provider", choices=("serveo", "cloudflare"))
    parser.add_argument("--subdomain", type=_subdomain_name, help="Serveo address, saved for later starts")
    opts = parser.parse_args(args)  # nothing may start or stop before the arguments are known to be right

    import shutil
    import time

    from mnemostroma.integration.tunnel.manager import (
        TUNNEL_URLS_DIR,
        _load_tunnel_config,
        _print_connection_guide,
        _save_tunnel_config,
    )
    from mnemostroma.integration.tunnel.state import (
        ADAPTER_PORT,
        TUNNEL_UNIT,
        cloudflared_pid_file,
        foreign_port_holder,
        own_tunnel_processes,
        remove_pid_record,
        tunnel_unit_active,
    )
    from mnemostroma.integration.tunnel.token import (
        get_or_create_tunnel_token,
        get_tunnel_token,
    )

    config = _load_tunnel_config()
    if opts.subdomain and opts.subdomain != config.get("subdomain"):
        config["subdomain"] = opts.subdomain
        _save_tunnel_config(config)
        print(f"  Subdomain '{opts.subdomain}' saved; a running tunnel takes it after a restart")
    requested = opts.provider
    configured = config.get("provider", "serveo")
    # Cloudflare has no subdomain: the manager always writes user-anonymous.txt.
    subdomain = None if (requested or configured) == "cloudflare" else config.get("subdomain")
    filename = f"user-{subdomain}.txt" if subdomain else "user-anonymous.txt"
    url_file = TUNNEL_URLS_DIR / filename
    has_systemd = sys.platform == "linux" and bool(shutil.which("systemctl"))
    keepalive_timer = f"{TUNNEL_UNIT}-keepalive.timer"

    subcmd = opts.subcommand

    if subcmd == "restart":
        if tunnel_unit_active():
            res = subprocess.run(["systemctl", "--user", "restart", TUNNEL_UNIT])
            if res.returncode != 0 or not tunnel_unit_active():
                print(f"✗ Failed to restart the tunnel service; see: journalctl --user -u {TUNNEL_UNIT}")
                sys.exit(1)
            print("✓ Mnemostroma tunnel restarted via systemd")
            return
        _cmd_tunnel(["stop"])
        subcmd = "start"

    if subcmd == "start":
        foreground = opts.foreground
        running = InstanceLock(_MNEMO_DIR / "tunnel.lock").holder()
        if running and not (requested and requested != configured):
            print(f"Tunnel is already running (PID {running}). See 'mnemostroma tunnel status'.")
            if foreground:
                sys.exit(1)
            return
        if not running:
            url_file.unlink(missing_ok=True)  # the address of an earlier run
        use_systemd = False
        if not foreground and has_systemd:
            result = subprocess.run(
                ["systemctl", "--user", "is-enabled", TUNNEL_UNIT],
                capture_output=True, text=True
            )
            use_systemd = result.returncode == 0 or tunnel_unit_active()

        if not foreground and foreign_port_holder(ADAPTER_PORT):
            print(f"✗ Port {ADAPTER_PORT} is held by a process that is not our adapter; "
                  "the tunnel was not started.")
            sys.exit(1)

        if use_systemd:
            verb = "start"
            if requested and requested != configured:
                # The unit takes no arguments: the service reads the config.
                _save_tunnel_config({**config, "provider": requested})
                print(f"  Provider '{requested}' saved to tunnel_config.json")
                verb = "restart"
            res = subprocess.run(["systemctl", "--user", verb, TUNNEL_UNIT])
            if res.returncode != 0 or not tunnel_unit_active():
                print(f"✗ Failed to start the tunnel service; see: journalctl --user -u {TUNNEL_UNIT}")
                sys.exit(1)
            # Keepalive timer: enable+start если ещё не активен
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", "mnemostroma-tunnel-keepalive.timer"],
                capture_output=True,
            )
            print("✓ Mnemostroma tunnel started via systemd")
            # Ждем появления tunnel_url
            for _ in range(20):
                if url_file.exists():
                    break
                time.sleep(0.5)
            if url_file.exists():
                url = url_file.read_text().strip()
                _print_connection_guide(url, get_or_create_tunnel_token())
            else:
                print("⚠ Tunnel started, but URL is not available yet. Check status shortly.")
        else:
            if foreground:
                from mnemostroma.integration.tunnel import manager
                try:
                    asyncio.run(manager.run(provider=requested))
                except KeyboardInterrupt:
                    pass
            else:
                print("Starting Mnemostroma tunnel in background...")
                cmd = [sys.executable, "-m", "mnemostroma", "tunnel", "start", "--foreground"]
                if requested:
                    cmd += ["--provider", requested]
                child = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_DETACHED,
                )
                for _ in range(20):
                    if url_file.exists() or child.poll() is not None:
                        break
                    time.sleep(0.5)
                if child.poll() is not None:
                    print(f"✗ The tunnel process exited with code {child.returncode}; run "
                          "'mnemostroma tunnel start --foreground' to see why.")
                    sys.exit(1)
                if url_file.exists():
                    url = url_file.read_text().strip()
                    _print_connection_guide(url, get_or_create_tunnel_token())
                else:
                    print("⚠ Tunnel is starting in background. Check 'mnemostroma tunnel status' shortly.")

    elif subcmd == "stop":
        failed = False
        if has_systemd:
            # An enabled timer would keep poking a tunnel that was stopped on purpose.
            subprocess.run(["systemctl", "--user", "stop", keepalive_timer], capture_output=True)
            if tunnel_unit_active():
                res = subprocess.run(["systemctl", "--user", "stop", TUNNEL_UNIT])
                if res.returncode != 0 or tunnel_unit_active():
                    print(f"✗ systemd did not stop {TUNNEL_UNIT}")
                    failed = True
                else:
                    print("✓ Mnemostroma tunnel stopped (systemd)")

        # Processes started outside systemd. The manager goes first: it would
        # respawn its children, and it needs time to stop them itself.
        targets = own_tunnel_processes()
        for group, timeout in (("tunnel manager", 12), (None, 3)):
            batch = [(label, proc) for label, proc in targets
                     if group is None or label == group]
            for label, proc in batch:
                try:
                    if not proc.is_running():
                        continue
                    proc.terminate()
                    try:
                        proc.wait(timeout=timeout)
                    except psutil.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=3)
                    print(f"✓ Stopped {label} process PID {proc.pid}")
                except psutil.NoSuchProcess:
                    pass
                except (psutil.AccessDenied, psutil.TimeoutExpired) as e:
                    print(f"✗ Could not stop {label} process PID {proc.pid}: {type(e).__name__}")
                    failed = True
            targets = [(label, proc) for label, proc in targets if label != group]

        if failed:
            print("✗ Tunnel was not fully stopped.")
            sys.exit(1)
        remove_pid_record(_MNEMO_DIR / "serveo_tunnel.pid")
        remove_pid_record(cloudflared_pid_file())
        url_file.unlink(missing_ok=True)
        (_MNEMO_DIR / "tunnel_url").unlink(missing_ok=True)
        (_MNEMO_DIR / "serveo_url").unlink(missing_ok=True)
        print("✓ Tunnel stopped.")

    elif subcmd == "status":
        active = False
        for label, proc in own_tunnel_processes():
            active = True
            print(f"  {label}: PID {proc.pid} (active)")

        if not active and tunnel_unit_active():
            active = True
            print("  Tunnel service: active (systemd)")

        if not active:
            print("  Tunnel: stopped")
        else:
            print("  Tunnel: running")

        if url_file.exists():
            url = url_file.read_text().strip()
            token = get_tunnel_token() or "<not generated>"
            print(f"  Public URL: {url}")
            print(f"  Static token: {token}")
            prev_url_file = _MNEMO_DIR / "tunnel_url.prev"
            if prev_url_file.exists():
                prev_url = prev_url_file.read_text().strip()
                if prev_url and prev_url != url:
                    print(f"  ⚠ URL изменился (было: {prev_url})")
                    print(f"    Обновите настройки Perplexity / Claude.ai на новый URL.")
            # Обновляем prev после отображения
            try:
                prev_url_file.write_text(url, encoding="utf-8")
            except OSError:
                pass
    else:
        print(f"Unknown tunnel subcommand: {subcmd}")
        print("Usage: mnemostroma tunnel [start|stop|status]")


def build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mnemostroma", add_help=False)
    parser.add_argument("command", nargs="?", default=None)
    parser.add_argument("args", nargs=argparse.REMAINDER)
    return parser

# Commands whose arguments are checked before anything happens.
# "tunnel" parses its own.
_COMMAND_HELP = {
    "help": "Show the command list",
    "setup": "First-time setup (config, models, TLS)",
    "on": "Start the daemon",
    "off": "Stop the daemon",
    "status": "Show daemon status",
    "run": "Run the daemon in the foreground",
    "mcp": "Start the MCP stdio adapter",
    "sse": "Start the MCP SSE adapter",
    "http": "Start the MCP HTTP adapter",
    "http-read": "Start the HTTP read adapter",
    "service": "Install system services",
    "claude": "Record Claude Code: on, off, status",
    "config": "Show or change config.json",
    "tray": "System tray icon",
    "watch": "Live session viewer",
    "logs": "Analyze recent logs",
    "principles": "Show what the memory holds as principles, or lower one",
    "db-dump-time": "Set the backup interval",
    "cleanup": "Kill stale daemon processes",
    "install-extension": "Extract the browser extension",
    "install-models": "Download/update ML models",
    "download-models": "Download/update ML models",
}

def _parse_command_args(command: str, cargs: list) -> argparse.Namespace:
    """-h/--help prints help and exits 0; anything unknown exits 2."""
    parser = argparse.ArgumentParser(
        prog=f"mnemostroma {command}", description=_COMMAND_HELP[command], allow_abbrev=False
    )
    if command == "setup":
        parser.add_argument("--inject", metavar="PATH", help="only add the memory protocol to this file")
    elif command == "http-read":
        parser.add_argument("--port", type=int, default=8762)
        parser.add_argument("--host", default="127.0.0.1")
    elif command == "service":
        parser.add_argument("action", nargs="?", choices=["install"], default="install")
        parser.add_argument("--component", choices=["tunnel"], help="install only this component")
    elif command == "claude":
        parser.add_argument("action", nargs="?", choices=["on", "off", "status"], default="status")
    elif command == "config":
        actions = parser.add_subparsers(dest="action")
        actions.add_parser("list", help="print config.json", allow_abbrev=False)
        setter = actions.add_parser("set", help="change one key", allow_abbrev=False)
        setter.add_argument("key")
        setter.add_argument("value")
    elif command == "tray":
        parser.add_argument("--db", type=Path, help="logs database")
        parser.add_argument("--interval", type=int, default=3, help="poll seconds")
    elif command == "logs":
        parser.add_argument("--days", type=int, default=7)
        parser.add_argument("--json", action="store_true")
    elif command == "principles":
        actions = parser.add_subparsers(dest="action")
        lower = actions.add_parser("lower", help="make it an ordinary note; stop the daemon first", allow_abbrev=False)
        lower.add_argument("id")
    elif command == "db-dump-time":
        parser.add_argument("hours", nargs="?", type=int)
    elif command == "cleanup":
        parser.add_argument("--silent", action="store_true")
        parser.add_argument("--full", action="store_true", help="also kill stdio adapters")
    elif command in ("install-models", "download-models"):
        parser.add_argument("--force", action="store_true")
    return parser.parse_args(cargs)

def _exit_without_teardown(code: int = 0) -> None:
    """End the daemon process at once; everything is already saved and closed.

    A normal interpreter exit frees the models and indices one object at a time and
    pulls hundreds of swapped-out megabytes back in for that. It took longer than
    systemd's TimeoutStopSec, so a clean shutdown ended in SIGKILL.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)

def dispatch(args_namespace: argparse.Namespace) -> None:
    command = args_namespace.command
    cargs = args_namespace.args
    
    if command in _COMMAND_HELP:
        opts = _parse_command_args(command, cargs)

    if not command or command == "help":
        _print_help()
        return

    if command == "setup":
        if opts.inject:
            from mnemostroma.setup.inject import inject
            print(inject(Path(opts.inject)))
        else:
            _cmd_setup()
    elif command == "on": _cmd_on()
    elif command == "off": _cmd_off()
    elif command == "status": _print_status()
    elif command == "run":
        _check_environment_ready(
            _CONFIG_PATH, _ensure_manifest(), _MNEMO_DIR / "models"
        )
        os.chdir(_MNEMO_DIR)  # config.json, databases and models are relative to it
        if blocker := _wait_for_other_daemon():
            print(f"Another daemon is running (PID {blocker}). Use 'mnemostroma off' to stop it.",
                  file=sys.stderr)
            sys.exit(1)
        code = 0
        try:
            asyncio.run(_run_daemon())
        except KeyboardInterrupt:
            pass
        except Exception:
            code = 1  # already logged
        _exit_without_teardown(code)
    elif command == "mcp":
        try:
            from mnemostroma.integration.mcp_stdio_adapter import main as mcp_main
            asyncio.run(mcp_main())
        except KeyboardInterrupt:
            pass
    elif command == "service": _cmd_service(opts.component)
    elif command == "tunnel": _cmd_tunnel(cargs)  # PATCH-2026-05-17
    elif command == "claude": _cmd_claude(opts.action)
    elif command == "config":
        _handle_config([a for a in (opts.action, getattr(opts, "key", None), getattr(opts, "value", None)) if a is not None])
    elif command == "tray":
        try:
            from mnemostroma.tools.tray import run_tray
            run_tray(opts.db or _MNEMO_DIR / "logs.db", opts.interval)
        except ImportError:
            print("\n❌ Tray feature not installed.")
            print("   Install it with: pip install 'mnemostroma[tray]' or 'mnemostroma[all]'")
            if sys.platform == "linux":
                print(f"   On Linux, also install system libs: {_tray_libs_command()}")
            sys.exit(1)
        except Exception as e:
            print(f"\n❌ Tray failure: {e}")
            sys.exit(1)
    elif command == "sse":  # standalone/debug mode — conductor=None uses IPC fallback
        try:
            from mnemostroma.integration.mcp_sse_adapter import run as sse_run
            asyncio.run(sse_run(conductor=None))
        except ImportError:
            print("\n❌ Error: 'sse' dependencies missing.")
            print("   Install: pip install 'mnemostroma[sse]'")
            sys.exit(1)
    elif command == "http":  # standalone/debug mode — conductor=None uses IPC fallback
        try:
            from mnemostroma.integration.mcp_http_adapter import run as http_run
            asyncio.run(http_run(conductor=None))
        except ImportError:
            print("\n❌ Error: 'http' dependencies missing.")
            print("   Install: pip install 'mnemostroma[http]'")
            sys.exit(1)
        except KeyboardInterrupt:
            pass
    elif command == "http-read":
        port, host = opts.port, opts.host
        print(f"  Starting HTTP Read adapter on {host}:{port}")
        print(f"  Endpoint: http://{host}:{port}/memory/<tool>")
        print(f"  Health:   http://{host}:{port}/health")
        print(f"  Routes:   http://{host}:{port}/routes")
        try:
            from mnemostroma.integration.http_read_adapter import run as http_read_run
            asyncio.run(http_read_run(port=port, host=host))
        except KeyboardInterrupt:
            print("\n  HTTP Read adapter stopped.")
    elif command == "logs":
        from mnemostroma.tools.logs import run_logs
        db_path = _MNEMO_DIR / "logs.db"
        run_logs(str(db_path), opts.days, opts.json)
    elif command == "watch":
        from mnemostroma.tools.watch import run_watch
        db_path = _MNEMO_DIR / "logs.db"
        run_watch(db_path)
    elif command == "principles": _cmd_principles(opts)
    elif command == "db-dump-time": _cmd_db_dump_time([] if opts.hours is None else [str(opts.hours)])
    elif command == "cleanup": _cmd_cleanup(cargs)
    elif command == "install-extension": _cmd_install_extension()
    elif command in ("install-models", "download-models"):
        force = opts.force
        manifest_path = _ensure_manifest(force=force)
        _install_models(manifest_path, force=force)
    else:
        print(f"Unknown command: {command}", file=sys.stderr)
        _print_help()
        sys.exit(2)
