# SPDX-License-Identifier: FSL-1.1-MIT
"""Argument validation shared by every transport that reaches Conductor.dispatch."""
from typing import Any

import jsonschema

from mnemostroma.integration.mcp_stdio_adapter import _TOOLS

_SCHEMAS: dict[str, dict] = {t["name"]: t["inputSchema"] for t in _TOOLS}

# Internal tools without an MCP schema: these arguments must be strings.
_REQUIRED_TEXT: dict[str, tuple[str, ...]] = {
    "observe": ("session_id", "text"),
    "observe_raw": ("session_id", "text"),
    "observe_user": ("text",),
    "outbox_put": ("session_id", "text"),
    "tool_hints": ("tool", "query"),
}


class ToolArgumentError(ValueError):
    """The caller sent arguments the tool cannot accept."""


def validate_tool_args(name: str, args: Any) -> None:
    """Raise ToolArgumentError; a missing required argument raises KeyError."""
    if not isinstance(args, dict):
        raise ToolArgumentError("arguments must be an object")

    for key in _REQUIRED_TEXT.get(name, ()):
        if not isinstance(args[key], str):
            raise ToolArgumentError(f"argument '{key}' must be a string")

    observed_at = args.get("observed_at") if name == "observe" else None
    if observed_at is not None and (isinstance(observed_at, bool) or not isinstance(observed_at, (int, float))):
        raise ToolArgumentError("argument 'observed_at' must be a number")

    schema = _SCHEMAS.get(name)
    if schema is None:
        return
    for key in schema.get("required", ()):
        args[key]  # KeyError is reported to the caller as a missing argument
    given = {k: v for k, v in args.items() if v is not None}
    try:
        jsonschema.validate(instance=given, schema=schema)
    except jsonschema.ValidationError as e:
        where = ".".join(str(p) for p in e.path) or "arguments"
        raise ToolArgumentError(f"invalid argument '{where}': {e.message[:200]}") from None
