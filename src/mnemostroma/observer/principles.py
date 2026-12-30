# SPDX-License-Identifier: FSL-1.1-MIT
"""Whose principle is it?

A principle stays in RAM and goes first in the search. A text that an agent has read
or repeated must not become one: only the user's own words may.
"""
from __future__ import annotations

import logging
import re

import numpy as np

from ..core import SystemContext
from .rule_examples import NOT_RULES, RULES
from .steps.base import IOEvent
from .utils import without_speaker_labels

logger = logging.getLogger("mnemostroma.observer.principles")

_DAY_SEC = 86400
_LONGEST_MESSAGE = 1500  # characters; what is longer is mostly pasted, not said
_SHORTEST_RULE = 10
_RIDGE = 3.0
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
_ANSWER = re.compile(r"^\[assistant\][ \t]*$", re.MULTILINE)


def words_of_user(event: IOEvent) -> str:
    """What the user said in the exchange; empty if that is not known.

    It ends at the first answer: a "[user]" line further on may be part of what the
    agent wrote.
    """
    text = event.text.strip()
    if event.role == "user":
        return text
    if event.role or not re.match(r"\[user\][ \t]*(\n|$)", text):
        return ""
    return without_speaker_labels(_ANSWER.split(text, maxsplit=1)[0]).strip()


async def _vector(ctx: SystemContext, text: str) -> np.ndarray:
    vector = np.asarray(await ctx.models.embedder.aencode(text), dtype=np.float32).flatten()
    return vector / max(float(np.linalg.norm(vector)), 1e-9)


async def learn_rules(ctx: SystemContext) -> None:
    """Weights that tell a standing rule from other sentences (ridge regression)."""
    if not ctx.models or ctx.models.embedder is None:
        return
    try:
        x = np.stack([await _vector(ctx, text) for text in (*RULES, *NOT_RULES)])
    except Exception as e:
        logger.error("no message will become a principle, the examples were not encoded: %r", e)
        return
    y = np.repeat([1.0, 0.0], [len(RULES), len(NOT_RULES)])
    centre = x.mean(axis=0)
    d = x - centre
    weights = np.linalg.solve(d.T @ d + _RIDGE * np.eye(d.shape[1]), d.T @ (y - y.mean()))
    ctx.rule_weights = (weights, float(y.mean() - centre @ weights))


async def is_principle_of_user(event: IOEvent, ctx: SystemContext, now: float) -> bool:
    """Has the user stated a standing rule in this exchange?

    Sentence by sentence: next to an answer, or to other sentences, a rule is lost.
    """
    words = words_of_user(event)
    if ctx.rule_weights is None or len(words) > _LONGEST_MESSAGE:
        return False
    # The memory does not know which exchanges belong to one conversation, so the limit is
    # for a day. The newest principles are never evicted: the ones of today are all in RAM.
    today = sum(sb.importance == "principle" and abs(now - sb.created_at) < _DAY_SEC and sid != event.session_id
                for sid, sb in ctx.ram_index.items())
    if today >= ctx.config.security.max_principles_per_session:
        return False
    weights, offset = ctx.rule_weights
    try:
        for sentence in _SENTENCE_END.split(words):
            if len(sentence.strip()) >= _SHORTEST_RULE and await _vector(ctx, sentence.strip()) @ weights + offset > 0.5:
                return True
    except Exception as e:
        logger.warning("principle not confirmed, embedding failed: %r", e)
    return False
