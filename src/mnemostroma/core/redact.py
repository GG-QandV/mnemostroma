# SPDX-License-Identifier: FSL-1.1-MIT
"""Mask credentials in text before it is stored in memory or logs.

Memory is read back by every connected agent and copied into backups, so a key pasted
into one chat must not stay there. Only shapes that are secrets with near certainty are
masked: losing an ordinary value from memory would be worse than useless.
"""
import re

_MASK = "[secret]"

# Whole match is the secret.
_TOKENS = re.compile(
    r"""
    -----BEGIN\ [A-Z ]*PRIVATE\ KEY-----.*?(?:-----END\ [A-Z ]*PRIVATE\ KEY-----|\Z)
    | \b(?:sk|pk|rk)-[A-Za-z0-9_-]{20,}               # OpenAI, Anthropic, OpenRouter
    | \b(?:sk|rk)_live_[A-Za-z0-9]{16,}               # Stripe
    | \bgh[pousr]_[A-Za-z0-9]{30,} | \bgithub_pat_[A-Za-z0-9_]{30,}
    | \bglpat-[A-Za-z0-9_-]{20,}
    | \bxox[abeoprs]-[A-Za-z0-9-]{10,}                # Slack
    | \bA(?:KIA|SIA)[A-Z0-9]{16}\b                    # AWS
    | \bAIza[A-Za-z0-9_-]{35}                         # Google
    | \bhf_[A-Za-z0-9]{30,} | \bgsk_[A-Za-z0-9]{30,}
    | \b\d{8,10}:AA[A-Za-z0-9_-]{33}                  # Telegram bot
    | (?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}   # JWT
    """,
    re.VERBOSE | re.DOTALL,
)

# Repetitions that can start at every character are bounded: this runs in the event loop
# on up to 400k characters, and an unbounded one is quadratic on input like "a-a-a-".
# Group 1 is kept, the value after it is the secret.
_VALUE = r"[^\s\"'`,;&<>\\]"
_LABELLED = (
    re.compile(rf"(?i)(\bbearer\s+)(?=[^\s]{{0,200}}\d){_VALUE}{{16,}}"),
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{1,20}://[^\s:/@]{1,200}:)[^\s@/]{1,500}(?=@)"),  # scheme://user:pass@host
    re.compile(
        rf"(?i)((?:\b|_)(?:password|passwd|pwd|passphrase|пароль)\\?[\"']?\s*[:=]\s*\\?[\"']?){_VALUE}{{6,}}"
    ),
    re.compile(
        r"(?i)((?:\b|_)(?:api[_-]?key|access[_-]?key|secret(?:[_-]?key)?|client[_-]?secret|"
        r"(?:access|auth|refresh|bot)?[_-]?token)\\?[\"']?\s*[:=]\s*\\?[\"']?)"
        rf"(?={_VALUE}{{0,200}}\d){_VALUE}{{12,}}"
    ),
)


def mask_secrets(text: str) -> str:
    """Replace credentials in ``text`` with ``[secret]``; everything else is unchanged."""
    text = _TOKENS.sub(_MASK, text)
    for pattern in _LABELLED:
        text = pattern.sub(rf"\1{_MASK}", text)
    return text
