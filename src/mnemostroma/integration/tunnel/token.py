# tunnel/token.py — управление tunnel_token (изолирован от ssetoken)
import contextlib
import os
import secrets
from pathlib import Path

from .state import write_private

TUNNEL_TOKEN_PATH = Path.home() / ".mnemostroma" / "tunnel_token"


def _restrict_existing() -> None:
    """Older versions left the token, and copies of it, readable by others."""
    copies = TUNNEL_TOKEN_PATH.parent / "tunnel_tokens"
    for path in (TUNNEL_TOKEN_PATH, *copies.glob("user-*.txt")):
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)


def get_or_create_tunnel_token() -> str:
    _restrict_existing()
    if TUNNEL_TOKEN_PATH.exists():
        return TUNNEL_TOKEN_PATH.read_text(encoding="utf-8").strip()
    token = secrets.token_urlsafe(32)
    write_private(TUNNEL_TOKEN_PATH, token)
    return token


def get_tunnel_token() -> str | None:
    if TUNNEL_TOKEN_PATH.exists():
        return TUNNEL_TOKEN_PATH.read_text(encoding="utf-8").strip()
    return None
