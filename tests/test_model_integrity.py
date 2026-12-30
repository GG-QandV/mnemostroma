"""The model files are the published ones, or somebody is told."""
import hashlib
import json
import logging
import sys
import types
from pathlib import Path

import pytest

from mnemostroma.cli import commands
from mnemostroma.conductor import Conductor
from mnemostroma.models import integrity
from mnemostroma.models.integrity import differing_files

GOOD, BAD = b"published", b"replaced"


@pytest.fixture
def installed(tmp_path):
    manifest = tmp_path / "models_manifest.json"
    manifest.write_text(json.dumps({"download_bundles": {"m": {
        "hf_repo": "org/m", "revision": "abc123", "local_dir": "models/m", "files": ["onnx/model.onnx", "tokenizer.json"],
        "sha256": [f"{hashlib.sha256(GOOD).hexdigest()}  onnx/model.onnx"]}}}))
    folder = tmp_path / "models" / "m"
    (folder / "onnx").mkdir(parents=True)
    (folder / "onnx" / "model.onnx").write_bytes(GOOD)
    (folder / "tokenizer.json").write_bytes(b"{}")
    return types.SimpleNamespace(manifest=manifest, models=tmp_path / "models", file=folder / "onnx" / "model.onnx")


def test_only_a_changed_file_is_named(installed):
    assert differing_files(installed.models, installed.manifest) == []
    installed.file.write_bytes(BAD)
    assert differing_files(installed.models, installed.manifest) == ["m/onnx/model.onnx"]
    installed.file.unlink()
    assert differing_files(installed.models, installed.manifest) == []  # missing files have a check of their own


def test_the_package_knows_every_file_and_the_revision():
    bundles = json.loads(integrity._PACKAGE_MANIFEST.read_text(encoding="utf-8"))["download_bundles"]
    for name, bundle in bundles.items():
        hashes = integrity.recorded_hashes(bundle)
        assert hashes.keys() == set(bundle["files"]), name
        assert all(len(h) == 64 for h in hashes.values())
        assert len(bundle["revision"]) == 40


@pytest.mark.parametrize("content, level, text", [
    (GOOD, logging.INFO, "verified"), (BAD, logging.ERROR, "m/onnx/model.onnx")])
async def test_the_daemon_says_so_and_goes_on(installed, monkeypatch, caplog, content, level, text):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(integrity.differing_files, "__defaults__", (installed.manifest,))
    installed.file.write_bytes(content)
    await Conductor()._verify_models(installed.models)
    assert [(r.levelno, text in r.getMessage()) for r in caplog.records if r.name.endswith("conductor")] == [(level, True)]


async def test_an_unreadable_manifest_does_not_stop_the_daemon(installed, monkeypatch, caplog):
    installed.manifest.write_text("{")
    monkeypatch.setattr(integrity.differing_files, "__defaults__", (installed.manifest,))
    await Conductor()._verify_models(installed.models)
    assert "not verified" in caplog.text


def _hub(monkeypatch, content):
    calls = []

    def download(repo_id, subfolder, filename, local_dir, **options):
        calls.append(options)
        target = Path(local_dir) / (subfolder or "") / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if filename == "model.onnx" else b"{}")
    hub = types.ModuleType("huggingface_hub")
    hub.hf_hub_download = download
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setenv("HF_TOKEN", "x")
    return calls


def test_a_download_of_the_recorded_revision(installed, monkeypatch):
    calls = _hub(monkeypatch, GOOD)
    commands._install_models(installed.manifest, force=True)
    assert [c["revision"] for c in calls] == ["abc123"] * 2
    assert all(c["force_download"] for c in calls)  # the old file must not count as the new one
    assert installed.file.read_bytes() == GOOD


def test_a_wrong_download_is_refused_and_removed(installed, monkeypatch, capsys):
    _hub(monkeypatch, BAD)
    with pytest.raises(SystemExit):
        commands._install_models(installed.manifest, force=True)
    assert "not the published one" in capsys.readouterr().out
    assert not installed.file.exists()
