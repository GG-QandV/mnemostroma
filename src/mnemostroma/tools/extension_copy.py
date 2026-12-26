# SPDX-License-Identifier: FSL-1.1-MIT
"""Keeps the unpacked extension that the browser loads equal to the packaged one."""
import filecmp
import shutil
from pathlib import Path

# Needed for development only
_SKIP_TOP = {"tests", "node_modules", "package.json", "package-lock.json", "vitest.config.js"}


def refresh_extension_copy(src: Path, dst: Path) -> int:
    """Copy new and changed files; return how many. Never deletes anything."""
    if dst.is_symlink():  # a developer points the browser at a working copy
        return 0
    changed = 0
    for source in sorted(src.rglob("*")):
        rel = source.relative_to(src)
        if rel.parts[0] in _SKIP_TOP or not source.is_file():
            continue
        target = dst / rel
        if target.is_file() and filecmp.cmp(source, target, shallow=False):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        changed += 1
    return changed
