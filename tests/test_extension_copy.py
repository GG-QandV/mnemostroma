"""The copy the browser loads must follow the installed release."""
import logging

from mnemostroma.cli import commands
from mnemostroma.tools.extension_copy import refresh_extension_copy


def _package(root, version):
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(exist_ok=True)
    (root / "manifest.json").write_text(f'{{"version": "{version}"}}')
    (root / "src" / "queue.js").write_text(f"// {version}")
    (root / "tests" / "a.test.js").write_text("x")


def test_updates_changed_files_and_keeps_the_rest(tmp_path):
    src, dst = tmp_path / "pkg", tmp_path / "copy"
    _package(src, "1")
    assert refresh_extension_copy(src, dst) == 2
    assert not (dst / "tests").exists()
    (dst / "mine.txt").write_text("keep")
    assert refresh_extension_copy(src, dst) == 0
    (src / "src" / "queue.js").write_text("// 2")
    assert refresh_extension_copy(src, dst) == 1
    assert (dst / "src" / "queue.js").read_text() == "// 2"
    assert (dst / "mine.txt").read_text() == "keep"


def test_a_linked_working_copy_is_left_alone(tmp_path):
    src, work, dst = tmp_path / "pkg", tmp_path / "work", tmp_path / "copy"
    _package(src, "2")
    _package(work, "1")
    dst.symlink_to(work)
    assert refresh_extension_copy(src, dst) == 0
    assert "1" in (work / "manifest.json").read_text()


def test_daemon_start_refreshes_an_existing_copy_only(tmp_path, monkeypatch, caplog):
    src = tmp_path / "pkg"
    _package(src, "2")
    monkeypatch.setattr(commands, "EXT_SRC", src)
    monkeypatch.setattr(commands, "_MNEMO_DIR", tmp_path / "data")
    copy = tmp_path / "data" / "extension"

    commands._refresh_loaded_extension()
    assert not copy.exists()

    _package(copy, "1")
    with caplog.at_level(logging.INFO, logger="mnemostroma"):
        commands._refresh_loaded_extension()
    assert (copy / "src" / "queue.js").read_text() == "// 2"
    assert "reload it in the browser" in caplog.text
