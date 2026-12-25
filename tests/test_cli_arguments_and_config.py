"""CLI arguments are checked before side effects; `config set` cannot break the config."""
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mnemostroma.cli import commands
from mnemostroma.config import Config

DEFAULT = Path(commands.__file__).parent.parent / "config_default.json"


def run_cli(*argv) -> int:
    try:
        commands.dispatch(commands.build_cli().parse_args(list(argv)))
    except SystemExit as e:
        return e.code
    return 0


@pytest.fixture
def side_effects(monkeypatch):
    mocks = {}
    for name in ("_cmd_setup", "_cmd_on", "_cmd_off", "_cmd_cleanup", "_cmd_service_linux",
                 "_print_status", "_ensure_manifest", "_install_models", "_cmd_install_extension",
                 "_cmd_config_set", "_cmd_db_dump_time"):
        mocks[name] = MagicMock()
        monkeypatch.setattr(commands, name, mocks[name])
    return mocks


@pytest.mark.parametrize("command", sorted(commands._COMMAND_HELP))
def test_help_only_prints(side_effects, capsys, command):
    assert run_cli(command, "--help") == 0
    assert "usage:" in capsys.readouterr().out
    assert not any(m.called for m in side_effects.values())


@pytest.mark.parametrize("argv", [
    ("setup", "--dry-run"), ("off", "now"), ("on", "--force"), ("cleanup", "--dry-run"),
    ("status", "-x"), ("install-models", "--forse"), ("service", "install", "--component", "ui"),
    ("service", "status"), ("config", "set", "a"), ("logs", "--days"), ("nonsense",),
])
def test_unknown_argument_stops_before_side_effects(side_effects, argv):
    assert run_cli(*argv) == 2
    assert not any(m.called for m in side_effects.values())


def test_documented_arguments_reach_the_command(side_effects):
    assert run_cli("cleanup", "--silent") == 0
    side_effects["_cmd_cleanup"].assert_called_once_with(["--silent"])
    assert run_cli("config", "set", "a.b", "-1") == 0
    side_effects["_cmd_config_set"].assert_called_once_with("a.b", "-1")
    assert run_cli("db-dump-time", "5") == 0
    side_effects["_cmd_db_dump_time"].assert_called_once_with(["5"])


@pytest.mark.parametrize("argv", [["--port", "9000"], ["--port=9000"]])
def test_http_read_port(monkeypatch, argv):
    seen = {}

    async def fake_run(port, host):
        seen["port"] = port

    monkeypatch.setattr("mnemostroma.integration.http_read_adapter.run", fake_run)
    assert run_cli("http-read", *argv) == 0
    assert seen["port"] == 9000


# ── config set ────────────────────────────────────────────────────────

@pytest.fixture
def config_path(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    shutil.copy(DEFAULT, path)
    path.chmod(0o600)
    monkeypatch.setattr(commands, "_CONFIG_PATH", path)
    monkeypatch.setattr(commands, "_read_pid", lambda *a: None)
    return path


@pytest.mark.parametrize("key,value", [
    ("resources", "5"),
    ("tools", "false"),
    ("resources.ram_hard_limit_mb", "lots"),
    ("resources.ram_hard_limit_mbb", "900"),
    ("tools.enabled", "1"),
    ("resources.window_min.x", "1"),
    ("mitm_proxy.port", "8765"),
])
def test_bad_value_leaves_config_untouched(config_path, key, value):
    before = config_path.read_bytes()
    with pytest.raises(SystemExit) as e:
        commands._cmd_config_set(key, value)
    assert e.value.code == 1
    assert config_path.read_bytes() == before
    assert list(config_path.parent.iterdir()) == [config_path]


def test_good_value_is_written_with_backup_and_mode(config_path):
    before = config_path.read_bytes()
    commands._cmd_config_set("resources.ram_hard_limit_mb", "900")
    commands._cmd_config_set("search.matrix_dtype", "16")
    cfg = Config.load(config_path)
    assert cfg.resources.ram_hard_limit_mb == 900
    assert cfg.search.matrix_dtype == "16"
    assert config_path.stat().st_mode & 0o777 == 0o600
    backup = config_path.with_name("config.json.bak")
    assert json.loads(backup.read_bytes())["resources"]["ram_hard_limit_mb"] == 900
    assert backup.read_bytes() != before


def test_failed_restart_is_reported(config_path, monkeypatch, capsys):
    def fake_systemctl(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1 if "restart" in cmd else 0, "", "unit broke")

    monkeypatch.setattr(commands, "_read_pid", lambda *a: 4242)
    monkeypatch.setattr(commands.subprocess, "run", fake_systemctl)
    monkeypatch.setattr(commands.sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/systemctl")
    with pytest.raises(SystemExit) as e:
        commands._cmd_config_set("tools.enabled", "false")
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "restart failed: unit broke" in out and "restarted via" not in out


def test_stopped_daemon_is_not_started(config_path, monkeypatch):
    on = MagicMock()
    monkeypatch.setattr(commands, "_cmd_on", on)
    commands._cmd_config_set("tools.enabled", "false")
    assert not on.called


# ── service install ───────────────────────────────────────────────────

@pytest.fixture
def linux_service(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/systemctl")

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(commands.subprocess, "run", fake_run)
    return tmp_path / ".config" / "systemd" / "user", calls


def test_service_without_systemctl_fails(linux_service, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert run_cli("service", "install") == 1


def test_service_failed_enable_fails(linux_service, monkeypatch):
    monkeypatch.setattr(
        commands.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, int("enable" in cmd), "", "no"),
    )
    assert run_cli("service", "install") == 1


def test_service_component_tunnel(linux_service):
    unit_dir, calls = linux_service
    assert run_cli("service", "install", "--component", "tunnel") == 0
    assert {p.name for p in unit_dir.iterdir()} == {
        "mnemostroma-tunnel.service", "mnemostroma-tunnel-keepalive.service",
        "mnemostroma-tunnel-keepalive.timer",
    }
    assert [c[-1] for c in calls if "enable" in c] == [
        "mnemostroma-tunnel.service", "mnemostroma-tunnel-keepalive.timer",
    ]
