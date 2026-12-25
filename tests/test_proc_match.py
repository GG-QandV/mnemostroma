# SPDX-License-Identifier: FSL-1.1-MIT
"""Regression tests for daemon process identification (core.proc_match).

The bug these lock down: process detection used a substring test over the
joined command line (`"mnemostroma" in " ".join(cmd) and "run" in cmd`, and
`pgrep -f` in the watchdog). Unrelated processes whose text merely mentioned
those words were matched, which made

  * `mnemostroma status` report `running (<foreign pid>)` with no daemon alive,
  * `_find_mnemo_processes` hand foreign PIDs to `kill()` (startup dedup,
    `cleanup`, `on`),
  * the watchdog SIGKILL an innocent process.

Observed live: a diagnostic shell running `... grep mnemostroma ... run ...`
had its PID written into `~/.mnemostroma/daemon.pid`.
"""
import pytest

from mnemostroma.core.proc_match import is_daemon_cmdline, iter_daemon_processes


# --- real daemon forms: must match --------------------------------------

@pytest.mark.parametrize("argv", [
    ["/home/user/.mnemostroma/venv/bin/python3", "-m", "mnemostroma", "run"],  # systemd unit
    ["/usr/bin/python3", "-m", "mnemostroma", "run"],
    ["python3", "-m", "mnemostroma", "conductor"],     # legacy
    ["/home/user/.local/bin/mnemostroma", "run"],        # console script
    ["/home/user/.local/bin/mnemostroma", "conductor"],
    ["python3", "-m", "mnemostroma", "--verbose", "run"],   # flag before subcommand
])
def test_matches_real_daemon(argv):
    assert is_daemon_cmdline(argv) is True


# --- the actual bug: foreign processes that merely mention the words -----

@pytest.mark.parametrize("argv", [
    # The live repro: a diagnostic shell whose text contains both words.
    ["/bin/bash", "-c", 'echo "=== mnemostroma ===" ; grep mnemostroma ; run'],
    ["/bin/bash", "-c", "systemctl status mnemostroma-daemon.service; echo run"],
    ["pgrep", "-f", "python.*-m mnemostroma run"],   # watchdog's own old probe
    ["grep", "-r", "mnemostroma", "."],
    ["/usr/bin/vim", "/home/user/projects/mnemostroma/src/mnemostroma/commands.py"],
])
def test_rejects_foreign_processes(argv):
    assert is_daemon_cmdline(argv) is False


# --- other mnemostroma entrypoints are not the daemon --------------------

@pytest.mark.parametrize("argv", [
    ["python3", "-m", "mnemostroma", "watch"],
    ["python3", "-m", "mnemostroma", "status"],
    ["python3", "-m", "mnemostroma.integration.http_proxy"],   # submodule, not the daemon
    ["python3", "-m", "mnemostroma.integration.mcp_sse_adapter"],
    ["python3", "-m", "mnemostroma", "tunnel", "start", "--foreground"],
    ["python3", "-m", "mnemostroma", "tunnel", "run"],
])
def test_rejects_other_entrypoints(argv):
    assert is_daemon_cmdline(argv) is False


# --- degenerate inputs ---------------------------------------------------

@pytest.mark.parametrize("argv", [None, [], ["python3"], ["python3", "-m"], ["python3", "-m", "myapp", "run"]])
def test_rejects_degenerate(argv):
    assert is_daemon_cmdline(argv) is False


# --- iter_daemon_processes honours skip_pids -----------------------------

def test_iter_skips_requested_pids(monkeypatch):
    class _P:
        def __init__(self, pid, cmd):
            self.pid = pid
            self.info = {"cmdline": cmd}

    procs = [
        _P(10, ["python3", "-m", "mnemostroma", "run"]),
        _P(11, ["python3", "-m", "mnemostroma", "run"]),
        _P(12, ["/bin/bash", "-c", "grep mnemostroma run"]),
    ]
    monkeypatch.setattr("psutil.process_iter", lambda *a, **k: procs)

    assert [p.pid for p in iter_daemon_processes()] == [10, 11]
    # skip_pids excludes a caller's own PID (e.g. the daemon during dedup)
    assert [p.pid for p in iter_daemon_processes(skip_pids={10})] == [11]
