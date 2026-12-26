# SPDX-License-Identifier: FSL-1.1-MIT
"""What the :8766 receiver takes from an /observe body, shared by both adapters."""
import json
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from mnemostroma.integration.common import observe_fields

_REMEMBERED = 1000
_MANIFEST = Path(__file__).parent.parent / "extension" / "manifest.json"


@lru_cache(maxsize=1)
def extension_version() -> str | None:
    """Version of the packaged extension; the browser may still run an older one."""
    try:
        return json.loads(_MANIFEST.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return None


def _observed_at(data: dict) -> float | None:
    """Epoch seconds of the capture; the delivery may come hours later."""
    value = data.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


class ObserveIntake:
    """Turns a body into arguments of ``observe`` and drops repeated deliveries."""

    def __init__(self) -> None:
        self._seen: OrderedDict[tuple, None] = OrderedDict()

    async def receive(self, data: Any, observe: Callable[[dict], Awaitable[Any]]) -> bool:
        """False if the body has no session_id or text. Errors of ``observe`` pass through."""
        session_id, text = observe_fields(data)
        if not session_id or not text:
            return False

        exchange, stamp = data.get("exchangeId"), data.get("timestamp")
        key = (session_id, exchange, stamp) if isinstance(exchange, str) and isinstance(stamp, str) else None
        if key in self._seen:
            return True

        args: dict[str, Any] = {"session_id": session_id, "text": text}
        observed_at = _observed_at(data)
        if observed_at is not None:
            args["observed_at"] = observed_at

        if key is not None:
            self._seen[key] = None  # before the call: a retry may arrive while it runs
            if len(self._seen) > _REMEMBERED:
                self._seen.popitem(last=False)
        try:
            await observe(args)
        except BaseException:
            self._seen.pop(key, None)
            raise
        return True
