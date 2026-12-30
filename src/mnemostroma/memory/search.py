# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
import re

import numpy as np

from ..core import SystemContext
from ..memory.session_index import SessionBrief
from .scoring import calculate_score

logger = logging.getLogger("mnemostroma.memory")

_RERANK_CHARS = 1000  # beyond this the 512-token pair is truncated anyway


_WORD_HITS = 10
_MAX_QUERY_WORDS = 24


def _closeness(distances: list[float], nearest: int | None = None) -> np.ndarray:
    """Distances rescaled to 1 (closest) .. 0 (farthest of the first ``nearest`` ones).

    Cosines of one result list differ by a few hundredths; unscaled, recency and
    importance outweigh them and the nearest session loses to any fresh one. Sessions
    found only by words come after the vector hits and may be much farther.
    """
    d = np.asarray(distances, dtype=np.float64)
    nearest = len(d) if nearest is None else nearest
    if not nearest:
        return np.zeros_like(d)
    near, far = d[:nearest].min(), d[:nearest].max()
    if far - near <= 1e-9:
        return (d <= far + 1e-9).astype(np.float64)
    return np.clip((far - d) / (far - near), 0.0, 1.0)


def _stretched(scores: list[float]) -> np.ndarray:
    """Raw reranker scores (logits) rescaled to 0 (worst of the query) .. 1 (best).

    A sigmoid puts nearly all of them close to 1, and their average with the closeness
    then halves the differences between the candidates. A spread below one logit says
    little and is not blown up.
    """
    s = np.asarray(scores, dtype=np.float64)
    return (s - s.min()) / max(s.max() - s.min(), 1.0) if len(s) else s


def _query_stems(query: str) -> list[str]:
    """Distinct words of the query; long ones lose their ending so that inflected forms match."""
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2]
    return list(dict.fromkeys(w[:-2] if len(w) > 5 else w for w in words))[:_MAX_QUERY_WORDS]


async def _word_matches(
    query: str, ctx: SystemContext, window: tuple[float, float] | None = None,
) -> dict[str, float]:
    """Sessions that contain the words of the query, with a relevance of 0..1.

    The share of matched words counts squared: a text with one common word must not
    push out what the vectors have found by meaning.
    """
    stems = _query_stems(query)
    if not stems or not ctx.persistence:
        return {}
    match = " OR ".join(f'"{s}"*' if len(s) > 3 else f'"{s}"' for s in stems)
    rows = await ctx.persistence.search_session_words(match, _WORD_HITS, *([window] if window else []))
    if not rows:
        return {}
    best = max(score for _, score, _ in rows) or 1.0
    found = {}
    for sid, score, text in rows:
        text = text.lower()
        share = sum(s in text for s in stems) / len(stems)
        found[sid] = max(score, 0.0) / best * share**2
    return found


def _distance(vector: np.ndarray, brief: SessionBrief) -> float:
    """Cosine distance to a session that the vector search did not return."""
    if brief.embedding is None:
        return 2.0
    other = np.asarray(brief.embedding, dtype=np.float32).flatten()
    query = np.asarray(vector, dtype=np.float32).flatten()
    norm = float(np.linalg.norm(other) * np.linalg.norm(query))
    return 1.0 - float(other @ query) / norm if norm else 2.0


async def _candidate_texts(candidates: list[SessionBrief], ctx: SystemContext) -> list[str]:
    """What the reranker reads: the start of the stored text, else brief and tags."""
    stored: dict[str, str] = {}
    if ctx.persistence:
        stored = await ctx.persistence.get_session_texts(
            [c.session_id for c in candidates], _RERANK_CHARS
        )
    return [
        stored.get(c.session_id)
        or (c.content_full or "")[:_RERANK_CHARS]
        or f"{c.brief} {' '.join(c.tags)}"
        for c in candidates
    ]


async def semantic_search(
    query: str,
    ctx: SystemContext,
    k: int = 20,
    top_n: int = 5,
    window: tuple[float, float] | None = None,
) -> list[SessionBrief]:
    """Hybrid search: nearest vectors and matching words, then reranking.
    
    Args:
        query: Search query string.
        ctx: System context.
        k: Number of candidates from KNN.
        top_n: Number of final results after reranking.
        window: Only sessions made at window[0] or later and before window[1].
        
    Returns:
        List[SessionBrief]: Top-N ranked results.
    """
    if not ctx.session_index or not ctx.models or not ctx.models.embedder:
        return []

    # 1. Vectorize query. The embedder adds its own query_prefix in encode(),
    # so the raw query is passed here to avoid a doubled prefix.
    manifest = getattr(ctx.config, "manifest", None)
    model_def = manifest.active_models.get("session_embedder") if manifest else None
    prefix = model_def.query_prefix if model_def else ""

    query_vector = await ctx.models.embedder.aencode(query)

    # Save query embedding as current intent for subsequent observer_pipeline calls.
    # This allows relevance = dot(session_embedding, intent) when new sessions are
    # created from the current context. None = no active intent → relevance 0.5.
    ctx.current_intent_vector = query_vector

    # 2. KNN Search in HNSW — lock prevents race with concurrent add_items
    labels, distances = [], []
    only: dict[str, set[int]] = {}
    if window:
        inside = {sid for sid, b in ctx.ram_index.items() if window[0] <= b.created_at < window[1]}
        if ctx.persistence:
            inside |= await ctx.persistence.session_ids_between(window)
        only["allowed"] = {label for label, sid in ctx.id_to_sid.items() if sid in inside}
    async with ctx.index_lock:
        if ctx.session_index.get_current_count():  # knn_query raises on an empty index
            labels, distances = ctx.session_index.knn_query(query_vector, k=k, **only)
    
    # Map labels back to session_ids (deduplicate — same sid may have multiple HNSW labels).
    # Each candidate keeps its own distance so skipped labels cannot shift the rest.
    nearest: dict[str, float] = {}
    for label, distance in zip(labels, distances, strict=False):
        sid = ctx.id_to_sid.get(int(label))
        if sid and sid not in nearest:
            nearest[sid] = float(distance)

    words = await _word_matches(query, ctx, window)
    found = [*nearest, *(sid for sid in words if sid not in nearest)]

    # Most of the memory is on disk; hits outside RAM are read without caching them there.
    briefs = {sid: ctx.ram_index[sid] for sid in found if sid in ctx.ram_index}
    evicted = [sid for sid in found if sid not in briefs]
    if evicted and ctx.persistence:
        briefs.update({b.session_id: b for b in await ctx.persistence.get_sessions_by_ids(evicted)})
    candidates = [briefs[sid] for sid in found if sid in briefs]
    candidate_distances = [
        nearest[b.session_id] if b.session_id in nearest else _distance(query_vector, b)
        for b in candidates
    ]

    if not candidates:
        return []
        
    # 3. Relevance: the better of vector closeness and word match, averaged with the
    # reranker when there is one. The reranker is an English model and close to noise on
    # other languages, so it must not decide alone. On 342 queries made of the words of a
    # real, mostly Russian memory the right note is among the candidates in 95-97% and in
    # the final top 5 in 93-95% of cases.
    n_nearest = sum(b.session_id in nearest for b in candidates)
    relevances = np.maximum(
        _closeness(candidate_distances, n_nearest),
        [words.get(b.session_id, 0.0) for b in candidates],
    )
    if ctx.models.reranker:
        texts = await _candidate_texts(candidates, ctx)
        raw_scores = await asyncio.get_running_loop().run_in_executor(
            None, ctx.models.reranker.score, query, texts
        )
        relevances = (relevances + _stretched(raw_scores)) / 2  # both in candidate order

    # KNN/HNSW Log (Privacy-conscious: no full query text)
    
    final_results = []
    for i, cand in enumerate(candidates):
        rel = float(relevances[i])
        
        cand.score = await calculate_score(
            rel, 
            cand.created_at, 
            cand.importance, 
            ctx, 
            profile="search",
            urgency_expired=cand.urgency_expired
        )
        final_results.append(cand)
            
    # Sort by final score
    final_results.sort(key=lambda x: x.score, reverse=True)
    
    # Rerank Log
    
    return final_results[:top_n]
