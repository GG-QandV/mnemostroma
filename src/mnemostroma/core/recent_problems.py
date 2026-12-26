# SPDX-License-Identifier: FSL-1.1-MIT
"""Counts recent warnings and errors of this process, for the tray."""
import logging
import time
from collections import deque


class RecentProblems(logging.Handler):
    """Works without logs.db, which released builds do not fill."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._records: deque[tuple[float, int]] = deque(maxlen=1000)

    def emit(self, record: logging.LogRecord) -> None:
        self._records.append((time.monotonic(), record.levelno))

    def count(self, window_sec: float = 60.0) -> tuple[int, int]:
        """``(errors, warnings)`` within the last ``window_sec`` seconds."""
        since = time.monotonic() - window_sec
        levels = [level for at, level in list(self._records) if at >= since]
        errors = sum(level >= logging.ERROR for level in levels)
        return errors, len(levels) - errors


recent_problems = RecentProblems()


def install() -> None:
    """Listen to every ``mnemostroma.*`` logger. Safe to call twice."""
    logging.getLogger("mnemostroma").addHandler(recent_problems)
