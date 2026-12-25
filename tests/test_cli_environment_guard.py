# SPDX-License-Identifier: FSL-1.1-MIT
"""Манифест в ~/.mnemostroma и проверка окружения перед стартом.

Демон читает манифест не из пакета, а из `~/.mnemostroma/models_manifest.json`
(`config.py:462`). Пока обновление туда не доезжало, апгрейд пакета оставлял старый
манифест: код новый, модели прежние, и ничего об этом не сообщало.
"""
import json

import pytest

from mnemostroma.cli import commands


@pytest.fixture
def mnemo_home(tmp_path, monkeypatch):
    """Изолированный ~/.mnemostroma и пакетный манифест рядом с ним."""
    home = tmp_path / "mnemo"
    home.mkdir()
    monkeypatch.setattr(commands, "_MNEMO_DIR", home)
    monkeypatch.setattr(commands, "_CONFIG_PATH", home / "config.json")

    # _ensure_manifest ищет пакетный манифест как Path(__file__).parent.parent,
    # поэтому достаточно подменить __file__ модуля на путь внутри tmp.
    pkg_manifest = tmp_path / "pkg" / "models_manifest.json"
    (tmp_path / "pkg" / "cli").mkdir(parents=True)
    monkeypatch.setattr(commands, "__file__", str(tmp_path / "pkg" / "cli" / "commands.py"))
    return home, pkg_manifest


def _write(path, version, bundle="gliner-small-v25", files=("model_quantized.onnx",)):
    path.write_text(json.dumps({
        "version": version,
        "active_models": {},
        "download_bundles": {
            bundle: {"local_dir": f"models/{bundle}", "files": list(files)},
        },
    }), encoding="utf-8")


# ── _ensure_manifest ─────────────────────────────────────────────────────────

def test_manifest_is_copied_when_absent(mnemo_home):
    home, pkg = mnemo_home
    _write(pkg, "1.2")

    result = commands._ensure_manifest()

    assert result == home / "models_manifest.json"
    assert json.loads(result.read_text())["version"] == "1.2"


def test_stale_manifest_is_refreshed_on_version_bump(mnemo_home):
    """Ровно тот случай, из-за которого апгрейд не доезжал до демона."""
    home, pkg = mnemo_home
    _write(pkg, "1.2")
    local = home / "models_manifest.json"
    _write(local, "1.1", bundle="distilbert-ner")

    commands._ensure_manifest()

    assert json.loads(local.read_text())["version"] == "1.2"
    assert "gliner-small-v25" in json.loads(local.read_text())["download_bundles"]
    backups = list(home.glob("models_manifest.json.*.bak"))
    assert backups, "старый манифест должен сохраниться рядом"
    assert json.loads(backups[0].read_text())["version"] == "1.1"


def test_same_version_is_left_alone(mnemo_home):
    """Иначе локальные правки манифеста стирались бы при каждом запуске."""
    home, pkg = mnemo_home
    _write(pkg, "1.2")
    local = home / "models_manifest.json"
    local.write_text(json.dumps({"version": "1.2", "marker": "трогали руками"}), encoding="utf-8")

    commands._ensure_manifest()

    assert json.loads(local.read_text())["marker"] == "трогали руками"
    assert not list(home.glob("*.bak"))


# ── _check_environment_ready ─────────────────────────────────────────────────

def test_missing_models_stop_the_start(mnemo_home, capsys):
    home, _pkg = mnemo_home
    (home / "config.json").write_text("{}", encoding="utf-8")
    manifest = home / "models_manifest.json"
    _write(manifest, "1.2")

    with pytest.raises(SystemExit) as exc:
        commands._check_environment_ready(home / "config.json", manifest, home / "models")

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "install-models" in out, "сообщение должно называть команду, которая чинит"


def test_complete_models_pass(mnemo_home):
    home, _pkg = mnemo_home
    (home / "config.json").write_text("{}", encoding="utf-8")
    manifest = home / "models_manifest.json"
    _write(manifest, "1.2")
    model_file = home / "models" / "gliner-small-v25" / "model_quantized.onnx"
    model_file.parent.mkdir(parents=True)
    model_file.write_text("x")

    commands._check_environment_ready(home / "config.json", manifest, home / "models")


def test_broken_config_stops_the_start(mnemo_home, capsys):
    home, _pkg = mnemo_home
    (home / "config.json").write_text("{не json", encoding="utf-8")
    manifest = home / "models_manifest.json"
    _write(manifest, "1.2")

    with pytest.raises(SystemExit):
        commands._check_environment_ready(home / "config.json", manifest, home / "models")
    assert "Invalid JSON" in capsys.readouterr().out
