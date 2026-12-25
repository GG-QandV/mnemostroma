"""Grace period for `mnemostroma off`: SIGTERM first, SIGKILL only via _stop_processes.

Contract: _cmd_off delegates to _stop_processes (wait_procs timeout is the
grace, default _STOP_GRACE_SEC). A process that exits on SIGTERM is reported
"stopped"; a stuck process (returned by _stop_processes) is reported killed.
"""
import os

import psutil

import mnemostroma.cli.commands as cmd


class _NoopReady:
    def unlink(self, missing_ok=False):
        return None


def _run_off(monkeypatch, stuck):
    calls = []

    def fake_stop(procs, grace=cmd._STOP_GRACE_SEC):
        calls.append((procs, grace))
        return stuck

    monkeypatch.setattr(cmd, "_stop_processes", fake_stop)
    monkeypatch.setattr(cmd, "_is_our_daemon", lambda pid: True)
    monkeypatch.setattr(cmd, "_read_pid", lambda pid_path=None: os.getpid())
    monkeypatch.setattr(cmd, "_remove_pid_safe", lambda pid, pid_path=None: None)
    monkeypatch.setattr(cmd, "_READY_FILE", _NoopReady())
    monkeypatch.setattr(cmd, "_systemd_units", lambda: [])
    return calls


def test_off_waits_beyond_5s_before_sigkill(monkeypatch, capsys):
    """Process exits on SIGTERM -> stopped, and SIGKILL path not taken."""
    calls = _run_off(monkeypatch, stuck=[])
    cmd._cmd_off()
    out = capsys.readouterr().out
    assert len(calls) == 1
    assert calls[0][0][0].pid == os.getpid()
    assert calls[0][1] == cmd._STOP_GRACE_SEC
    assert "stopped" in out
    assert "killed" not in out


def test_off_sigkills_only_after_full_grace(monkeypatch, capsys):
    """Process ignoring SIGTERM -> _stop_processes reports it stuck -> killed."""
    stuck = [psutil.Process(os.getpid())]
    calls = _run_off(monkeypatch, stuck=stuck)
    cmd._cmd_off()
    out = capsys.readouterr().out
    assert len(calls) == 1
    assert calls[0][1] == cmd._STOP_GRACE_SEC
    assert "killed" in out
