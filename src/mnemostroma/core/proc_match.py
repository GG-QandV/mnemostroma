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

    Explicitly rejected: ``watch``, ``tunnel start``, ``tunnel run``, ``sse``,
    ``http``, ``-m mnemostroma.integration.*`` submodules, other applications,
    and any shell/grep whose text merely mentions these words.
    """
    if not cmd:
        return False

    argv0 = Path(cmd[0]).name

    if argv0.startswith("python"):
        if "-m" not in cmd:
            return False
        rest = cmd[cmd.index("-m") + 1:]
        # rest[0] must be exactly the top-level package, not a submodule.
        if not rest or rest[0] != "mnemostroma":
            return False
        tail = rest[1:]
    elif argv0 == "mnemostroma":
        tail = cmd[1:]
    else:
        return False

    # The first non-flag token is the subcommand; flags before it are ignored
    # (e.g. `-m mnemostroma --verbose run`).
    subcommand = next((tok for tok in tail if not tok.startswith("-")), None)
    return subcommand in DAEMON_VERBS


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
    return found
