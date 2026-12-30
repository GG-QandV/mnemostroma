"""Behavioural tests for the C-16/C-19/C-21/T-21 small-fix batch."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest


def test_watch_runs_coroutine_inside_curses_wrapper(monkeypatch):
    from mnemostroma.tools import watch

    state = {"active": False}
    seen = {}

    async def fake_curses(stdscr, db_path, interval, window_sec):
        seen["stdscr"] = stdscr
        seen["inside_wrapper"] = state["active"]

    def fake_wrapper(fn, *args):
        state["active"] = True
        try:
            return fn("SCR", *args)
        finally:
            state["active"] = False

    monkeypatch.setattr(watch, "run_watch_curses", fake_curses)
    monkeypatch.setattr(watch.curses, "wrapper", fake_wrapper)
    watch.run_watch(Path("logs.db"))
    assert seen == {"stdscr": "SCR", "inside_wrapper": True}


def test_claude_wrapper_quotes_ca_path_with_space(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        ca = tmp_path / "dir with space" / "ca.pem"
        ca.parent.mkdir(parents=True)
        ca.write_text("x")
        fakebin = tmp_path / "bin"
        fakebin.mkdir()
        fake = fakebin / "claude"
        fake.write_text('#!/bin/bash\nprintf "%s" "$NODE_EXTRA_CA_CERTS"\n')
        fake.chmod(0o755)
        wrapper = tmp_path / "wrap-claude"
        from mnemostroma.setup.claude_wrapper import write_claude_wrapper

        write_claude_wrapper(wrapper, ca, port)
        env = {**os.environ, "PATH": f"{fakebin}:{os.environ['PATH']}"}
        for name in ("HTTPS_PROXY", "NODE_EXTRA_CA_CERTS"):  # set by `mnemostroma claude on`
            env.pop(name, None)
        res = subprocess.run(
            ["bash", str(wrapper)], capture_output=True, text=True, env=env, timeout=5
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == str(ca)
    finally:
        srv.close()


def test_install_models_checks_every_file(tmp_path, monkeypatch):
    from mnemostroma.cli import commands

    manifest = tmp_path / "models_manifest.json"
    bundle_dir = tmp_path / "models" / "b"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "f1").write_bytes(b"1")  # f2 missing: bundle is NOT installed
    manifest.write_text(json.dumps({
        "download_bundles": {
            "b": {"hf_repo": "r", "local_dir": "models/b", "files": ["f1", "f2"], "size_mb": 1}
        }
    }))
    calls = []

    def fake_download(repo_id, subfolder, filename, local_dir, **options):
        calls.append(filename)
        (Path(local_dir) / filename).write_bytes(b"x")

    fake_hub = types.ModuleType("huggingface_hub")
    fake_hub.hf_hub_download = fake_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)
    monkeypatch.setenv("HF_TOKEN", "x")

    commands._install_models(manifest, force=False)
    assert calls == ["f2"]
    assert (bundle_dir / "f2").exists()


def test_inject_refuses_json_and_keeps_file(tmp_path):
    from mnemostroma.setup.inject import inject

    target = tmp_path / "config.json"
    target.write_text('{"a": 1}\n')
    with pytest.raises(ValueError, match="JSON"):
        inject(target)
    assert target.read_text() == '{"a": 1}\n'


def test_inject_keeps_first_backup(tmp_path):
    from mnemostroma.setup.inject import inject, undo

    target = tmp_path / "agent.md"
    target.write_text("v1\n")
    first = inject(target)
    assert first.backup.read_text() == "v1\n"
    undo(target)
    target.write_text("v2\n")
    second = inject(target)
    assert first.backup.read_text() == "v1\n"  # first backup untouched
    assert second.backup != first.backup
    assert second.backup.read_text() == "v2\n"


def test_service_install_keeps_bak_when_unit_differs(tmp_path, monkeypatch):
    from mnemostroma.cli import commands

    home = tmp_path / "home"
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    dest = unit_dir / "mnemostroma-daemon.service"
    dest.write_text("OLD-CONTENT\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("shutil.which", lambda name: "/bin/systemctl" if name == "systemctl" else None)
    monkeypatch.setattr(commands.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stderr=""))

    commands._cmd_service_linux()
    assert dest.read_text() != "OLD-CONTENT\n"
    assert (unit_dir / "mnemostroma-daemon.service.bak").read_text() == "OLD-CONTENT\n"


def test_dead_cli_helpers_removed():
    from mnemostroma.cli import commands

    for name in ("_backup_db", "_detect_install_mode", "_patch_systemd_units", "_open_watch_terminal"):
        assert not hasattr(commands, name)


def test_tray_watch_uses_resolved_executable(monkeypatch):
    from mnemostroma.integration.tunnel import resolve as resolve_mod
    from mnemostroma.tools import tray

    monkeypatch.setattr(
        resolve_mod, "resolve_mnemostroma_executable",
        lambda: ["/fake/my python", "-m", "mnemostroma"],
    )
    captured = {}
    monkeypatch.setattr(tray.subprocess, "Popen", lambda cmd: captured.setdefault("cmd", cmd))
    app = object.__new__(tray.DaemonTrayApp)
    app._open_watch()
    joined = " ".join(captured["cmd"])
    assert "/fake/my python" in joined or "'/fake/my python'" in joined
    assert "-m mnemostroma watch" in joined
    assert captured["cmd"][-1].startswith("'/fake/my python'")
