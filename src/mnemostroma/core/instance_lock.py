# SPDX-License-Identifier: FSL-1.1-MIT
"""One running instance per data directory.

The kernel drops the lock when its owner dies, however it dies, so unlike a pid file
it never goes stale and cannot point at a stranger that got the same pid.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    # A Windows lock also blocks reading, so it covers a byte far behind the pid.
    _LOCK_OFFSET = 1024

    def _try_lock(fd: int) -> None:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class InstanceLock:
    """Held from acquire() until release() or the end of the process."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Take the lock and record our pid; False if another process holds it."""
        if self._fd is not None:
            return True
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _try_lock(fd)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd
        return True

    def release(self) -> None:
        """Let go. The file stays: deleting it would let two owners lock two files."""
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def holder(self) -> int | None:
        """Pid of the process that holds the lock now, None if it is free."""
        if self._fd is not None:
            return os.getpid()
        try:
            fd = os.open(self._path, os.O_RDWR)
        except OSError:
            return None
        try:
            try:
                _try_lock(fd)
                return None
            except OSError:
                os.lseek(fd, 0, os.SEEK_SET)
                text = os.read(fd, 32).decode(errors="replace").strip()
                return int(text) if text.isdigit() else None
        finally:
            os.close(fd)
