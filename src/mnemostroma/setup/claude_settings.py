# SPDX-License-Identifier: FSL-1.1-MIT
"""Sends Claude Code through port 8767, and back.

Three variables in the ``env`` section of Claude Code's own settings file, the only ones
its desktop app obeys. What they were before is remembered, everything else in the file
stays as it is.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_LOCAL = "127.0.0.1,localhost,::1"


class SettingsError(Exception):
    """Nothing was changed; the text says why."""


def settings_file() -> Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config) if config else Path.home() / ".claude") / "settings.json"


def _ours(port: int, authority: Path) -> dict[str, str]:
    return {
        "HTTPS_PROXY": f"http://127.0.0.1:{port}",
        "NO_PROXY": _LOCAL,
        "NODE_EXTRA_CA_CERTS": str(authority),
    }


def _read(path: Path) -> dict[str, Any]:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise SettingsError(f"{path} cannot be read: {type(e).__name__}") from None
    if not isinstance(settings, dict) or not isinstance(settings.get("env", {}), dict):
        raise SettingsError(f"{path} has an unknown form")
    return settings


def _write(path: Path, data: dict[str, Any]) -> None:
    path = path.resolve()  # the file may be a link
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    new = path.with_name(path.name + ".mnemostroma-new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    os.replace(new, path)


def is_on(settings: Path, port: int = 8767) -> bool:
    try:
        return _read(settings).get("env", {}).get("HTTPS_PROXY") == f"http://127.0.0.1:{port}"
    except SettingsError:
        return False


def turn_on(settings: Path, memory: Path, authority: Path, port: int = 8767) -> None:
    """``memory`` keeps what the variables were before."""
    if is_on(settings, port):
        return
    data = _read(settings)
    env, ours = dict(data.get("env", {})), _ours(port, authority)
    if env.get("HTTPS_PROXY"):
        raise SettingsError("Claude Code already uses another proxy (HTTPS_PROXY in its settings)")
    _write(memory, {"had_env": "env" in data, "before": {name: env.get(name) for name in ours}, "ours": ours})
    _write(settings, {**data, "env": {**env, **ours}})


def turn_off(settings: Path, memory: Path) -> None:
    """Put back what was there; a variable changed by someone else since is left alone."""
    data = _read(settings)
    kept = _read(memory)
    env = dict(data.get("env", {}))
    for name, value in kept.get("ours", {}).items():
        if env.get(name) == value:
            before = kept["before"][name]
            if before is None:
                del env[name]
            else:
                env[name] = before
    if env or kept.get("had_env", True):
        data["env"] = env
    else:
        data.pop("env", None)
    _write(settings, data)
    memory.unlink(missing_ok=True)
