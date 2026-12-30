# SPDX-License-Identifier: FSL-1.1-MIT
"""Whose principle is it?

A principle is never evicted and goes first in the search. A text that an agent has read
or repeated must not become one: only the user's own words may.
"""
from __future__ import annotations

import logging
import re

from ..core import SystemContext
from ..models.embedding_utils import embed_session_text
from .marker import _classify, _get_anchor_vectors
from .steps.base import IOEvent
from .utils import without_speaker_labels

logger = logging.getLogger("mnemostroma.observer.principles")

_DAY_SEC = 86400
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


async def is_principle_of_user(event: IOEvent, ctx: SystemContext, now: float) -> bool:
    """For an exchange that reads like a principle: may it be stored as one?"""
    words = words_of_user(event)
    if len(words) < 5:
        return False
    if words != without_speaker_labels(event.text.strip()).strip():  # there is an answer too
        try:
            vector, _, _ = await embed_session_text(ctx.models.embedder, words)
        except Exception as e:
            logger.warning("principle not confirmed, embedding failed: %r", e)
            return False
        if _classify(vector, _get_anchor_vectors(ctx))[0] != "principle":
            return False
    # The memory does not know which exchanges belong to one conversation, so the limit is
    # for a day. Principles are never evicted: the ones of today are all in RAM.
    today = sum(sb.importance == "principle" and abs(now - sb.created_at) < _DAY_SEC and sid != event.session_id
                for sid, sb in ctx.ram_index.items())
    return today < ctx.config.security.max_principles_per_session
