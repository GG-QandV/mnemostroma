# SPDX-License-Identifier: FSL-1.1-MIT
"""Exact values (links, versions, numbers, hashes, addresses) found in a text.

The observer keeps them in precision_log, where ctx_precision reads them. Pure regex.
"""
import re
from typing import Any

# Reuse patterns from filter.py — precision-relevant types (expanded)
_CHECK_TYPES = ("link", "version", "number", "hash", "ip", "port", "uuid", "api", "config")

_COMPILED: dict[str, re.Pattern] = {}


def _get_compiled() -> dict[str, re.Pattern]:
    """Lazy-compile patterns from filter.py to avoid circular import at module load."""
    global _COMPILED
    if not _COMPILED:
        from ..observer.filter import PRECISION_PATTERNS
        _COMPILED = {
            name: re.compile(pattern)
            for name, pattern in PRECISION_PATTERNS.items()
            if name in _CHECK_TYPES
        }
    return _COMPILED


def precision_extract(text: str) -> list[dict[str, Any]]:
    """Extract precision artifacts from text.

    Returns list of {type, value, raw} for link/version/number types only.
    """
    results = []
    for ptype, pattern in _get_compiled().items():
        for match in pattern.finditer(text):
            results.append({
                "type": ptype,
                "value": match.group(0).strip(),
                "raw": match.group(0),
            })
    return results


def _derive_context_tag(artifact: dict[str, Any], text: str) -> str:
    """Heuristic: extract the last meaningful word before the artifact in text.

    Used as a grouping key: same artifact type + same context → same slot.
    Returns "unknown" if no meaningful word found.
    """
    value = artifact["value"]
    idx = text.find(value)
    if idx == -1:
        return "unknown"
    prefix = text[max(0, idx - 40):idx].strip()
    words = [w for w in prefix.split() if len(w) > 3 and w.isalpha()]
    return words[-1].lower() if words else "unknown"
