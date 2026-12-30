# SPDX-License-Identifier: FSL-1.1-MIT
"""Follows the messages of one direction of an HTTP/1.1 connection as its bytes pass by."""
from __future__ import annotations

from collections.abc import Callable

_LONGEST_HEAD = 256 * 1024


class Malformed(Exception):
    pass


class Follower:
    """``feed`` returns the same bytes, with each head as ``on_head`` gave it back.

    ``on_head(first_line, headers)`` gets the lines and returns them, changed or not, and
    whether a body may follow. A head is held back until it is complete. After an error in
    the bytes or in a callback everything passes unchanged and ``broken`` says why.
    """

    def __init__(
        self,
        on_head: Callable[[bytes, list[bytes]], tuple[list[bytes], bool]],
        on_body: Callable[[bytes], None],
        on_end: Callable[[], None],
        until_close: bool = False,
    ) -> None:
        self._on_head, self._on_body, self._on_end = on_head, on_body, on_end
        self._until_close = until_close  # an answer without a length ends with the connection
        self._held = b""
        self._state, self._left = "head", 0
        self.broken: Exception | None = None  # not followed any more, the bytes go on

    def feed(self, data: bytes) -> bytes:
        if self.broken:
            return data
        self._held += data
        out = bytearray()
        while self._held:
            before = self._held
            try:
                if not self._step(before, out):
                    break
            except Exception as e:  # nothing of `before` is in `out` yet
                self.broken, self._held = e, b""
                return bytes(out + before)
        return bytes(out)

    def _step(self, held: bytes, out: bytearray) -> bool:
        """Move one piece from ``held`` to ``out``; False if it is not complete."""
        if self._state == "head":
            end = held.find(b"\r\n\r\n")
            if end < 0:
                if len(held) > _LONGEST_HEAD:
                    raise Malformed("head")
                return False
            piece, self._held = self._head(held[:end]), held[end + 4:]
        elif self._state in ("body", "chunk", "rest"):
            size = len(held) if self._state == "rest" else self._left
            piece, self._held = held[:size], held[size:]
            self._on_body(piece)
            if self._state != "rest":
                self._left -= len(piece)
                if not self._left:
                    if self._state == "body":
                        self._finish()
                    else:
                        self._state = "chunk end"
        else:  # the lines around chunks
            end = held.find(b"\r\n")
            if end < 0:
                if len(held) > _LONGEST_HEAD:
                    raise Malformed("chunk")
                return False
            piece, self._held = held[:end + 2], held[end + 2:]
            self._chunk_line(held[:end])
        out += piece
        return True

    def closed(self) -> None:
        """The connection ended."""
        if self._state == "rest":
            self._finish()

    def _finish(self) -> None:
        self._state = "head"
        self._on_end()

    def _head(self, head: bytes) -> bytes:
        first, *lines = head.split(b"\r\n")
        lines, has_body = self._on_head(first, lines)
        length, chunked = None, False
        for line in lines:
            name, _, value = line.partition(b":")
            name, value = name.strip().lower(), value.strip().lower()
            if name == b"content-length":
                if not value.isdigit() or length not in (None, int(value)):
                    raise Malformed("length")
                length = int(value)
            elif name == b"transfer-encoding":
                chunked = value.endswith(b"chunked")
        if not has_body:
            self._finish()
        elif chunked:
            self._state = "chunk size"
        elif length:
            self._state, self._left = "body", length
        elif length is None and self._until_close:
            self._state = "rest"
        else:
            self._finish()
        return b"\r\n".join([first, *lines]) + b"\r\n\r\n"

    def _chunk_line(self, line: bytes) -> None:
        if self._state == "chunk size":
            try:
                self._left = int(line.split(b";")[0], 16)
            except ValueError:
                raise Malformed("chunk size") from None
            if self._left < 0:
                raise Malformed("chunk size")
            self._state = "chunk" if self._left else "trailer"
        elif self._state == "chunk end":
            if line:
                raise Malformed("chunk end")
            self._state = "chunk size"
        elif not line:
            self._finish()
