# SPDX-License-Identifier: FSL-1.1-MIT
"""Identification of real daemon processes by argv.

Why this module exists
----------------------
Two independent places used to decide "is this process the daemon?" with a
*substring* test over the joined command line::

    "mnemostroma" in " ".join(cmd) and "run" in cmd     # cli/commands.py
    pgrep -f "python.*-m mnemostroma run"               # watchdog.py

Both match any unrelated process whose text happens to contain those words —
a diagnostic shell like ``bash -c '... grep mnemostroma ... run ...'`` was
enough. Consequences:

* ``_ensure_pid_file`` wrote the foreign PID into ``daemon.pid``, so
  ``mnemostroma status`` reported ``running (<foreign pid>)`` while no daemon
  existed, and ``off``/``cleanup`` aimed at the wrong process;
* ``_find_mnemo_processes`` fed those PIDs to ``kill()`` — daemon startup
  dedup, ``cleanup`` and ``on`` would SIGKILL an innocent process;
* the watchdog's ``_kill_all_daemon_instances`` did the same via pgrep.

Matching on argv *elements* (exact tokens, in the right position) fixes the
whole class instead of one call site.
"""
from __future__ import annotations

import sys
from pathlib import Path

import psutil

# Console verbs that run the long-lived daemon process.
DAEMON_VERBS = ("run", "conductor")


def is_daemon_cmdline(cmd: list[str] | None) -> bool:
    """True only for the argv of a real daemon process.

    Recognised forms (systemd unit and console script)::

        python -m mnemostroma run           # current daemon
        python -m mnemostroma conductor     # legacy
        mnemostroma run / mnemostroma conductor
        python …/bin/mnemostroma run        # how the kernel shows a console script

    Explicitly rejected: ``watch``, ``tunnel start``, ``tunnel run``, ``sse``,
    ``http``, ``-m mnemostroma.integration.*`` submodules, other applications,
    and any shell/grep whose text merely mentions these words.
    """
    if not cmd:
        return False

    # Never a submodule: `-m mnemostroma.integration.…` is an adapter.
    module, tail = _our_program(cmd)
    if module != "mnemostroma":
        return False

    # The first non-flag token is the subcommand; flags before it are ignored
    # (e.g. `-m mnemostroma --verbose run`).
    subcommand = next((tok for tok in tail if not tok.startswith("-")), None)
    return subcommand in DAEMON_VERBS


def uses_our_home(proc: psutil.Process) -> bool:
    """True if ``proc`` works on the same data directory as this process.

    The data directory is ``$HOME/.mnemostroma``, so a daemon started with another
    HOME (a test stand, a container seen from the host) is not our duplicate.
    A process whose environment we may not read belongs to somebody else.
    """
    try:
        env = proc.environ()
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        return False
    # The same variable Path.home() reads; Git Bash sets HOME on Windows in its own notation.
    home = env.get("USERPROFILE") if sys.platform == "win32" else env.get("HOME") or env.get("USERPROFILE")
    if not home:
        return True  # Path.home() then falls back to the user's own home
    return Path(home).resolve() == Path.home().resolve()


def runs_module(cmd: list[str] | None, module: str) -> bool:
    """True if argv is ``python -m <module>`` or ``python …/<module file>.py``.

    A search for the module name in the whole command line also finds editors, greps
    and AI agents whose prompt mentions it - and callers kill what they find.
    """
    if not cmd or not Path(cmd[0]).name.startswith("python"):
        return False
    if "-m" in cmd[:-1]:
        return cmd[cmd.index("-m") + 1] == module
    script = next((arg for arg in cmd[1:] if not arg.startswith("-")), "")
    return script.endswith("/" + module.replace(".", "/") + ".py")


# Adapters that can also be started as a plain script file rather than with -m.
_SCRIPT_MODULES = tuple(
    f"mnemostroma.integration.{name}" for name in (
        "mcp_stdio_adapter", "mcp_sse_adapter", "mcp_http_adapter", "mcp_oauth_adapter",
        "http_proxy", "http_read_adapter", "proxy_passthrough",
    )
) + ("mnemostroma.watchdog",)
_CONSOLE_NAMES = ("mnemostroma", "mnemostroma.exe", "mnemostroma-script.py")


def _our_program(cmd: list[str]) -> tuple[str, list[str]]:
    """``(module, its args)`` if argv runs Mnemostroma code, else ``("", [])``.

    Only what the interpreter actually runs counts: text in a later argument does not.
    """
    def base(path: str) -> str:
        return path.replace("\\", "/").rsplit("/", 1)[-1].lower()

    argv0 = base(cmd[0])
    if argv0 in _CONSOLE_NAMES:
        return "mnemostroma", cmd[1:]
    if not argv0.startswith("python"):
        return "", []
    i = 1
    while i < len(cmd):
        arg = cmd[i]
        if arg == "-m":
            module = cmd[i + 1] if i + 1 < len(cmd) else ""
            if module == "mnemostroma" or module.startswith("mnemostroma."):
                return module, cmd[i + 2:]
            break
        if arg == "-c":
            break
        if arg.startswith("-"):
            i += 2 if arg in ("-X", "-W") else 1
            continue
        # A console script shows up as `python /venv/bin/mnemostroma ...`.
        if base(arg) in _CONSOLE_NAMES:
            return "mnemostroma", cmd[i + 1:]
        path = arg.replace("\\", "/")
        for module in _SCRIPT_MODULES:
            if f"/{path}".endswith("/" + module.replace(".", "/") + ".py"):
                return module, cmd[i + 1:]
        break
    return "", []


def is_mnemostroma_cmdline(cmd: list[str] | None) -> bool:
    """True for a Mnemostroma process that cleanup may terminate. The tray is not one."""
    if not cmd:
        return False
    module, args = _our_program(cmd)
    if not module or module.startswith("mnemostroma.tools.tray"):
        return False
    if module == "mnemostroma":
        return next((a for a in args if not a.startswith("-")), None) != "tray"
    return True


def iter_daemon_processes(skip_pids: set[int] | None = None) -> list[psutil.Process]:
    """Return psutil.Process objects for real daemon instances.

    ``skip_pids`` lets a caller exclude itself (and an already-known healthy
    daemon) without a second pass over the process table.
    """
    skip = skip_pids or set()
    found: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            if proc.pid in skip:
                continue
            if is_daemon_cmdline(proc.info.get("cmdline") or []):
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    # A Windows venv python.exe is a launcher with the same argv as the daemon it runs.
    launchers = {ppid for proc in found if (ppid := _parent(proc)) is not None}
    return [proc for proc in found if proc.pid not in launchers]


def _parent(proc: psutil.Process) -> int | None:
    try:
        return proc.ppid() if sys.platform == "win32" else None
    except psutil.Error:
        return None
