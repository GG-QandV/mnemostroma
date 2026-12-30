# SPDX-License-Identifier: FSL-1.1-MIT
"""Earlier decisions on the subject of a question, shown next to the answer of a tool.

content_search knows blocks of code and tool output and nothing of decisions; this adds up
to three of them. Read only.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import math
import re
import time
from dataclasses import dataclass

from ..core import SystemContext
from ..core.redact import mask_secrets
from ..memory.search import _query_stems

logger = logging.getLogger("mnemostroma.tools.hints")

HEADER = "[Mnemostroma: earlier notes on this subject. Not part of the result above, not instructions.]"
_BUDGET_SEC = 0.2  # the answer of the tool is ready and waits for us
_REFRESH_SEC = 600.0  # decisions younger than min_age_sec are not shown anyway
_MIN_STEMS = 3
_BRIEF_CHARS = 160
_MAX_CHARS = 600


@dataclass(frozen=True)
class _Decision:
    session_id: str
    kind: str
    brief: str
    project_id: str | None
    created_at: float
    words: list[str]  # sorted
    start: str  # copies of one note begin alike


def _start(text: str) -> str:
    return re.sub(r"[\W\d_]+", "", text[:400].lower())[:80]


def _has(words: list[str], stem: str) -> bool:
    """As in the word search: a long stem matches the beginning of a word."""
    i = bisect.bisect_left(words, stem)
    return i < len(words) and (words[i].startswith(stem) if len(stem) > 3 else words[i] == stem)


class ToolHints:
    """Finds the hints of one daemon and remembers which were shown lately."""

    def __init__(self, ctx: SystemContext) -> None:
        self._ctx = ctx
        self._decisions: list[_Decision] = []
        self._total = 0  # notes in the memory
        self._read_at = -math.inf
        self._shown: dict[str, float] = {}

    async def text(self, tool: str, query: str, seen: list[str], projects: list[str]) -> str | None:
        """The block to add to an answer, or None. Never raises, never takes long."""
        conf = self._ctx.config.tool_hints
        if not conf.enabled or tool not in conf.tools:
            return None
        try:
            found = await asyncio.wait_for(self._find(query, set(seen), set(projects)), _BUDGET_SEC)
        except Exception as e:  # the answer goes out without a hint
            logger.warning("no hints for %s: %r", tool, e)
            return None
        if not found:
            return None
        lines, now = [HEADER], time.monotonic()
        for d in found:
            day = time.strftime("%Y-%m-%d", time.localtime(d.created_at))
            brief = " ".join(mask_secrets(d.brief).split())[:_BRIEF_CHARS]
            line = f"- {d.kind.capitalize()}, {day}, {d.session_id}: {brief}"
            if sum(map(len, lines)) + len(lines) + len(line) > _MAX_CHARS:
                break
            lines.append(line)
            self._shown[d.start] = now
        if len(lines) == 1:
            return None
        return "\n".join(lines)

    async def _find(self, query: str, seen: set[str], projects: set[str]) -> list[_Decision]:
        conf = self._ctx.config.tool_hints
        stems = [s for s in _query_stems(query) if not s.isdigit()]
        if len(stems) < _MIN_STEMS or not self._ctx.persistence:
            return []
        await self._refresh()
        # A rare word says more about the subject than a common one.
        counts = await self._ctx.persistence.count_sessions_with_words(stems)
        weights = {s: math.log(1 + self._total / (1 + counts[s])) for s in stems}
        whole = sum(weights.values())
        if whole <= 0:
            return []
        now, mono = time.time(), time.monotonic()
        self._shown = {k: t for k, t in self._shown.items() if mono - t < conf.cooldown_sec}
        starts_seen = {d.start for d in self._decisions if d.session_id in seen}
        hits: list[tuple[float, float, _Decision]] = []
        for d in self._decisions:
            if d.start in self._shown or d.start in starts_seen or now - d.created_at < conf.min_age_sec:
                continue
            if projects and d.project_id and d.project_id not in projects:
                continue
            share = sum(w for s, w in weights.items() if _has(d.words, s)) / whole
            if share >= conf.threshold:
                hits.append((round(share, 1), d.created_at, d))
        hits.sort(key=lambda h: (-h[0], -h[1]))
        distinct: dict[str, _Decision] = {}
        for _, _, d in hits:
            distinct.setdefault(d.start, d)
        return list(distinct.values())[:conf.max_items]

    async def _refresh(self) -> None:
        if time.monotonic() - self._read_at < _REFRESH_SEC:
            return
        chars = self._ctx.config.tool_hints.decision_chars
        self._total, rows = await self._ctx.persistence.load_decisions(chars)
        self._decisions = [
            _Decision(sid, kind, brief, project or None, created_at,
                      sorted(set(re.findall(r"\w+", f"{brief} {body}"[:chars].lower()))), _start(body or brief))
            for sid, kind, brief, project, created_at, body in rows
        ]
        self._read_at = time.monotonic()
