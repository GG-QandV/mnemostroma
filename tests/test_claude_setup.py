# SPDX-License-Identifier: FSL-1.1-MIT
"""Switching Claude Code to the proxy and back, and what must survive what."""
import asyncio
import json
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemostroma import watchdog
from mnemostroma.cli import commands
from mnemostroma.integration import http_proxy
from mnemostroma.setup import claude_settings as module
from mnemostroma.setup.claude_settings import SettingsError, is_on, turn_off, turn_on
from mnemostroma.setup.claude_wrapper import write_claude_wrapper

CA = Path("/x/claude-ca.pem")


@pytest.fixture
def files(tmp_path):
    return tmp_path / "settings.json", tmp_path / "before.json"


@pytest.mark.parametrize("before", [
    {}, {"env": {}}, {"model": "opus", "hooks": {"Stop": []}, "env": {"A": "ы", "NODE_EXTRA_CA_CERTS": "/old.pem"}}, None,
])
def test_on_and_off_leave_no_trace(files, before):
    settings, memory = files
    if before is not None:
        settings.write_text(json.dumps(before))
        settings.chmod(0o640)
    turn_on(settings, memory, CA)
    turn_on(settings, memory, CA)  # twice does not forget what was before
    env = json.loads(settings.read_text())["env"]
    assert is_on(settings) and env["HTTPS_PROXY"] == "http://127.0.0.1:8767" and env["NODE_EXTRA_CA_CERTS"] == str(CA)
    assert "127.0.0.1" in env["NO_PROXY"] and "api.anthropic.com" not in env["NO_PROXY"]
    turn_off(settings, memory)
    assert json.loads(settings.read_text()) == (before or {}) and not memory.exists() and not is_on(settings)
    if before is not None:
        assert settings.stat().st_mode & 0o777 == 0o640


def test_off_leaves_what_others_changed(files):
    settings, memory = files
    turn_on(settings, memory, CA)
    data = json.loads(settings.read_text())
    data["env"]["NODE_EXTRA_CA_CERTS"], data["new"] = "/theirs.pem", 1
    settings.write_text(json.dumps(data))
    turn_off(settings, memory)
    assert json.loads(settings.read_text()) == {"env": {"NODE_EXTRA_CA_CERTS": "/theirs.pem"}, "new": 1}


@pytest.mark.parametrize("content", ["{", "[]", '{"env": 5}', '{"env": {"HTTPS_PROXY": "http://company:3128"}}'])
def test_a_file_that_is_not_understood_is_not_touched(files, content):
    settings, memory = files
    settings.write_text(content)
    with pytest.raises(SettingsError):
        turn_on(settings, memory, CA)
    assert settings.read_text() == content and not memory.exists()


def test_a_link_stays_a_link(files, tmp_path):
    settings, memory = files
    (tmp_path / "real.json").write_text("{}")
    settings.symlink_to(tmp_path / "real.json")
    turn_on(settings, memory, CA)
    assert settings.is_symlink() and is_on(tmp_path / "real.json")


@pytest.fixture
def cli(monkeypatch, files, tmp_path):
    monkeypatch.setattr(module, "settings_file", lambda: files[0])
    monkeypatch.setattr(commands, "_MNEMO_DIR", tmp_path)
    state = SimpleNamespace(alive=True)

    async def healthy(timeout):
        return state.alive
    monkeypatch.setattr(watchdog, "_proxy_healthy", healthy)
    return state


def test_on_needs_a_proxy_that_answers(cli, files, capsys):
    cli.alive = False
    with pytest.raises(SystemExit):
        commands.dispatch(SimpleNamespace(command="claude", args=["on"]))
    assert not files[0].exists()
    cli.alive = True
    commands.dispatch(SimpleNamespace(command="claude", args=["on"]))
    assert is_on(files[0])
    cli.alive = False
    with pytest.raises(SystemExit):
        commands.dispatch(SimpleNamespace(command="claude", args=["status"]))
    assert "claude off" in capsys.readouterr().out
    commands.dispatch(SimpleNamespace(command="claude", args=["off"]))  # works without the proxy
    assert not is_on(files[0])


@pytest.mark.parametrize("on", [True, False])
def test_off_does_not_cut_claude_off(cli, files, tmp_path, monkeypatch, on):
    if on:
        turn_on(*files, CA)
    stopped = []
    monkeypatch.setattr(commands, "_read_pid", lambda: None)
    monkeypatch.setattr(commands, "_systemd_units", lambda: [f"mnemostroma-{n}.service" for n in ("daemon", "direct", "proxy")])
    monkeypatch.setattr(commands.autostart, "installed", lambda: [])
    monkeypatch.setattr(commands, "_systemctl",
                        lambda *a: stopped.extend(a[1:]) or subprocess.CompletedProcess(a, 0, "", ""))
    commands._cmd_off()
    assert ("mnemostroma-proxy.service" in stopped) is not on
    assert ("mnemostroma-direct.service" in stopped) is not on and "mnemostroma-daemon.service" in stopped


def test_the_proxy_does_not_stop_with_the_daemon():
    root = Path(__file__).parent.parent
    for unit in ("src/mnemostroma/service_templates/linux", "scripts/linux"):
        for name in ("proxy", "direct"):
            lines = (root / unit / f"mnemostroma-{name}.service").read_text().splitlines()
            assert not [x for x in lines if x.startswith(("BindsTo", "PartOf", "Requires"))]
            assert "StartLimitIntervalSec=0" in lines[:lines.index("[Service]")]
        for file in (root / unit).glob("*.service"):  # it would kill whoever holds the port
            assert "fuser" not in file.read_text(), file.name


@pytest.mark.parametrize("content, capture", [
    (None, True), ("{", False), ("{}", False), ('{"claude": {"exclude_directories": ["/x"]}}', False)])
def test_the_proxy_starts_with_any_config(monkeypatch, tmp_path, content, capture):
    monkeypatch.setattr(http_proxy, "_MNEMO_DIR", tmp_path)
    if content:
        (tmp_path / "config.json").write_text(content)
    config, inject = http_proxy._settings()
    assert config.capture is capture and not inject


@pytest.mark.parametrize("encrypted", [True, False])
async def test_the_watchdog_knows_a_healthy_proxy(monkeypatch, tmp_path, encrypted):
    """With and without the certificate of the older way, and without a daemon."""
    monkeypatch.setattr(http_proxy, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(http_proxy, "_PROXY_PID", tmp_path / "proxy.pid")
    monkeypatch.setattr(http_proxy, "_SOCKET", tmp_path / "daemon.sock")
    if encrypted:
        from mnemostroma.setup.tls import generate_passthrough_tls
        generate_passthrough_tls(tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    task = asyncio.create_task(http_proxy.run(port))
    try:
        for _ in range(60):
            if await watchdog._proxy_healthy(5, port):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("a healthy proxy would be killed")
        assert (tmp_path / "certs" / "claude-ca.pem").exists()
        assert len(http_proxy._delivery) == 0
        reply = json.loads((await http_proxy.health(None)).body)
        assert reply["status"] == "ok" and reply["mcpConfirmed"] is False and reply["claude"]["waiting"] == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("alive, inherited, expected", [
    (True, None, "ours||CA"), (False, "ours", "||"), (True, "http://company:1", "http://company:1||"),
])
def test_the_launcher_leads_to_anthropic_only(tmp_path, alive, inherited, expected):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        if alive:
            probe.listen()
        port = probe.getsockname()[1]
        ours, authority = f"http://127.0.0.1:{port}", tmp_path / "a b" / "ca.pem"
        (tmp_path / "claude").write_text('#!/bin/bash\necho "$HTTPS_PROXY|$ANTHROPIC_BASE_URL|$NODE_EXTRA_CA_CERTS"\n')
        (tmp_path / "claude").chmod(0o755)
        write_claude_wrapper(tmp_path / "mnemo", authority, port)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "ANTHROPIC_BASE_URL": "https://127.0.0.1:8767", "OPENMODEL_API_KEY": "k"}
        if inherited:
            env["HTTPS_PROXY"] = inherited.replace("ours", ours)
        done = subprocess.run([tmp_path / "mnemo"], env=env, capture_output=True, text=True, timeout=10)
    assert done.stdout.strip() == expected.replace("ours", ours).replace("CA", str(authority)), done.stderr
