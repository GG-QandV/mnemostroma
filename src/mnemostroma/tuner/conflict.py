# SPDX-License-Identifier: FSL-1.1-MIT
import difflib
import logging
import re
import time
from typing import Any

import numpy as np

from ..core import SystemContext
from ..memory.hnsw import ram_neighbours
from ..memory.session_index import SessionBrief

logger = logging.getLogger("mnemostroma.tuner")

# Decisions about one thing. For this model two unrelated texts are about 0.85 alike
# (median over real records), different subjects reach 0.90, one subject starts at 0.92.
_SAME_SUBJECT = 0.91
_INSTEAD = re.compile(r"\b(?:вместо|замість|instead of|rather than)\b", re.IGNORECASE)


def _decisions(sb: SessionBrief) -> list[str]:
    """What the observer recognised as decisions in this record."""
    return [tag.partition(":")[2].strip() for tag in sb.tags or () if tag.startswith("decision:")]


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _telling(words: list[str]) -> set[str]:
    return {w for w in words if len(w) > 3}


def _choice_reversed(a: str, b: str) -> bool:
    """"X instead of Y" against "Y instead of X"."""
    sides = [[_telling(_words(part)) for part in _INSTEAD.split(text, maxsplit=1)] for text in (a, b)]
    if len(sides[0]) < 2 or len(sides[1]) < 2:
        return False
    (chosen_a, rejected_a), (chosen_b, rejected_b) = sides
    return bool(chosen_a & rejected_b and chosen_b & rejected_a)


def _one_thing_replaced(a: str, b: str) -> bool:
    """The same sentence with another value in one place: "port 8764" and "port 9100".

    A rewording changes several places and a refinement only adds words, neither is a
    contradiction. When in doubt the answer is no: a false flag keeps two records from
    ever leaving RAM and teaches the experience layer a failure that never was.
    """
    words_a, words_b = _words(a), _words(b)
    if not _telling(words_a) & _telling(words_b):
        return False
    if _words(_INSTEAD.split(a)[0]) == _words(_INSTEAD.split(b)[0]):
        return False  # the same choice, only another thing was rejected
    changes = [
        op for op, *_ in difflib.SequenceMatcher(None, words_a, words_b, autojunk=False).get_opcodes()
        if op != "equal"
    ]
    return changes == ["replace"]


def cosine_similarity(vec_a: np.ndarray, vec_b: np.ndarray) -> float:
    """Calculate cosine similarity safely."""
    norm_a = np.linalg.norm(vec_a)
    norm_b = np.linalg.norm(vec_b)
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return float(np.dot(vec_a, vec_b) / (norm_a * norm_b))

def decisions_contradict(sb_a: SessionBrief, sb_b: SessionBrief, embedder: Any) -> bool:
    """One subject, different conclusions (tuner_specification_v1.4.md § 6).

    Compares the decisions, not the conversations around them: records without a
    decision have nothing to contradict.
    """
    if sb_a.project_id and sb_b.project_id and sb_a.project_id != sb_b.project_id:
        return False
    for a in _decisions(sb_a):
        for b in _decisions(sb_b):
            if _choice_reversed(a, b):
                return True
            if embedder is not None and _one_thing_replaced(a, b):
                if cosine_similarity(embedder.encode(a), embedder.encode(b)) > _SAME_SUBJECT:
                    return True
    return False

def check_conflict(new_sb: SessionBrief, ctx: SystemContext) -> bool:
    """Check for conflicting decisions in memory.

    Scans the nearest live sessions (cosine > 0.85, a coarse filter only). If one of them
    holds a decision that contradicts a decision of the new one, flags both.

    Logs detailed analysis including:
    - Index state (count, k_to_query)
    - Similarity scores of all neighbors
    - Entities comparison
    - Final conflict determination
    """
    if not ctx.session_index or new_sb.embedding is None:
        logger.debug(f"check_conflict skip: no index or embedding for {new_sb.session_id}")
        return False

    vec = new_sb.embedding

    # Query nearest 10 via HNSW
    count = ctx.session_index.get_current_count()
    if count == 0:
        logger.debug(f"check_conflict skip: index empty for {new_sb.session_id}")
        return False
    k_to_query = min(10, count)

    try:
        labels, distances = ram_neighbours(ctx, vec.reshape(1, -1), k_to_query)
    except Exception as e:
        logger.warning(f"Failed HNSW knn_query for conflict check: {e}")
        return False

    # Ensure items exist
    if not labels:
        logger.debug(f"check_conflict: no neighbors found for {new_sb.session_id}")
        return False

    # Log neighbor analysis
    neighbors_analyzed = []
    conflict_found = False

    for label, dist in zip(labels, distances):
        cosine_sim = 1.0 - float(dist)

        neighbor_info = {
            "similarity": round(cosine_sim, 4),
            "passed_threshold": cosine_sim > 0.85,
        }

        if cosine_sim <= 0.85:
            neighbors_analyzed.append(neighbor_info)
            continue

        sid = ctx.id_to_sid.get(int(label))
        if not sid or sid == new_sb.session_id:
            neighbor_info["skipped_reason"] = "self_reference" if sid == new_sb.session_id else "no_mapping"
            neighbors_analyzed.append(neighbor_info)
            continue

        neighbor_sb = ctx.ram_index.get(sid)
        if not neighbor_sb:
            neighbor_info["skipped_reason"] = "not_in_ram"
            neighbors_analyzed.append(neighbor_info)
            continue

        neighbor_info["neighbor_id"] = sid
        neighbor_info["neighbor_importance"] = neighbor_sb.importance
        neighbor_info["new_importance"] = new_sb.importance

        # Check importance bounds
        if neighbor_sb.importance in ("critical", "important") and new_sb.importance in ("critical", "important"):
            # Time proximity gate: skip if sessions are too close in time
            # (same dialog → false positive)
            min_age = getattr(ctx.config.tuner, "conflict_min_age_sec", 7200)
            if abs(new_sb.created_at - neighbor_sb.created_at) < min_age:
                neighbor_info["skipped_reason"] = "time_proximity"
                neighbors_analyzed.append(neighbor_info)
                continue

            if decisions_contradict(new_sb, neighbor_sb, ctx.models.embedder):
                # Flag both sessions
                new_sb.conflict_flag = True
                neighbor_sb.conflict_flag = True

                neighbor_info["contradicts"] = True
                logger.info(f"Conflict detected between {new_sb.session_id} and {sid} (sim={cosine_sim:.2f})")
                conflict_found = True
            else:
                neighbor_info["contradicts"] = False
        else:
            neighbor_info["skipped_reason"] = "importance_mismatch"

        neighbors_analyzed.append(neighbor_info)

    # Log analysis results
    logger.debug(f"Conflict check {new_sb.session_id}: {len(neighbors_analyzed)} neighbors, conflict={conflict_found}")

    return conflict_found

async def tuner_check(entity: SessionBrief, ctx: SystemContext) -> SessionBrief:
    """Pass memory representation through Tuner checks before saving.

    Implements Conflict Detector (Phase 3). Semantic Drift, Anchor Validator,
    and Embedding Recalibrator are deferred to future patches.
    """
    start_ms = time.time() * 1000
    flags = []
    analysis_data = {
        "session_id": entity.session_id,
        "importance": entity.importance,
        "brief": entity.brief[:100] if entity.brief else "",
        "tags": entity.tags,
        "has_embedding": entity.embedding is not None,
    }

    # Log START of check
    if hasattr(ctx, "log_writer") and ctx.log_writer:
        pass

    # 1. Conflict check (blocks dissolution if flagged)
    conflict_details = {}
    if check_conflict(entity, ctx):
        flags.append("conflict")
        conflict_details["detected"] = True
    else:
        conflict_details["detected"] = False

    latency = (time.time() * 1000) - start_ms

    # Log RESULT of check with full details
    if hasattr(ctx, "log_writer") and ctx.log_writer:
        result_data = {
            "detected": bool(flags),
            "flags": flags,
            "session_id": entity.session_id,
            "importance": entity.importance,
            "conflict_details": conflict_details,
            "embedding_available": entity.embedding is not None,
            "latency_ms": round(latency, 2),
        }

    return entity
