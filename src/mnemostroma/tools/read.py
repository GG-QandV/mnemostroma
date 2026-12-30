import logging
import time
from typing import Any

from ..core import SystemContext
from ..feedback.implicit import signal_use
from ..memory.search import semantic_search
from ..memory.session_index import age_signal
from .response_builder import build_search_response
from .time_utils import enrich_with_time, parse_exact_time_with_mask, parse_window

logger = logging.getLogger("mnemostroma.tools.read")

_TAG_SCAN_LIMIT = 500  # rows read from disk per tag search, before the age filter


async def ctx_get(session_id: str, ctx: SystemContext) -> Any | None:
    """Retrieve session from RAM or lazy load via session_repo."""
    if session_id in ctx.ram_index:
        sb = ctx.ram_index[session_id]
        await signal_use(session_id, ctx)
        return sb

    # Lazy load via Repository
    if ctx.session_repo:
        sb, error = await ctx.session_repo.load(session_id)
        if error is None:
            ctx.ram_index[session_id] = sb
            label = ctx.get_session_label(session_id)
            ctx.sid_to_id[session_id] = label
            ctx.id_to_sid[label] = session_id
            await signal_use(session_id, ctx)
            return sb

    return None

def _match_project(sb: Any, project_id: str | None, cross_project: bool) -> bool:
    """Filter session/projection by project_id if scoping is active."""
    if cross_project or project_id is None:
        return True
    sb_project_id = getattr(sb, "project_id", None)
    return sb_project_id in (None, project_id)


def _window(after: str | None, before: str | None) -> tuple[float, float] | None:
    try:
        return parse_window(after, before)
    except ValueError as e:
        from ..tool_args import ToolArgumentError  # imports the adapters, hence lazy
        raise ToolArgumentError(f"invalid 'after' or 'before': {e}") from None


async def ctx_semantic(
    query: str, 
    ctx: SystemContext, 
    k: int = 20, 
    top_n: int = 5,
    project_id: str | None = None,
    cross_project: bool = False,
    after: str | None = None,
    before: str | None = None,
) -> list[Any]:
    """Perform high-precision semantic search.

    Feeds returned session IDs into ImplicitFeedbackTracker for IGNORE
    detection (rapid re-query < 5s) and deferred USE signals.

    Args:
        query: Search query string.
        ctx: System context.
        k: Candidates limit for ANN.
        top_n: Final results after reranking.
        after, before: Dates, both included: only sessions of these days.
    """
    start = time.time()
    window = _window(after, before)
    results = await semantic_search(query, ctx, k=k, top_n=max(top_n * 3, 20), **({"window": window} if window else {}))
    results = [
        sb for sb in results
        if _match_project(sb, project_id, cross_project)
    ][:top_n]
    latency = (time.time() - start) * 1000

    # B02: Emit IGNORE/USE signals via tracker (feedback_loop_v1.5.md § 4)
    tracker = getattr(ctx, "feedback_tracker", None)
    if tracker:
        returned_ids = [sb.session_id for sb in results]
        await tracker.on_semantic_query(returned_ids)

    # Log tool call (v1.0 spec Point #13)

    return results

async def ctx_search(
    tags: list[str],
    ctx: SystemContext,
    importance: str | None = None,
    age: str | None = None,
    limit: int = 10,
    exact_time: str | None = None,
) -> dict[str, Any] | list[Any]:
    """Search sessions by tags (RAM) or by exact time with optional tag filter.

    When exact_time is provided:
        - Parses the time string with optional X-mask (minute/hour/day precision)
        - Scans RAM index for matching sessions; falls back to SQL if RAM is empty
        - Applies tags/importance as additional filters (tags=[] skips tag filter)
        - Returns a SearchResponse dict with tiered protection against context overflow

    When exact_time is absent:
        - Legacy behaviour: pure RAM tag-intersection scan
        - tags must be non-empty

    Args:
        tags: Tag intersection filter. Optional when exact_time is provided.
        ctx: SystemContext.
        importance: Optional importance filter.
        age: Optional age_signal filter (legacy path only).
        limit: Max results for legacy path; not applied to exact_time path.
        exact_time: Time string with optional X-mask, e.g. "27/04/26 21:18:XX".

    Returns:
        dict (SearchResponse) when exact_time is provided.
        List[SessionBrief] for legacy tag-only path (backward compatible).
    """
    # ── PLAN B: exact_time path ──────────────────────────────────────────────
    if exact_time is not None:
        # 1. Parse time string → [lo, hi)
        lo, hi = parse_exact_time_with_mask(exact_time)
        if lo is None:
            # hi holds the error message when lo is None
            error_msg: str = hi  # type: ignore[assignment]
            return [{"error": error_msg, "exact_time_received": exact_time}]

        # 2. RAM scan — fast path (~0.1ms)
        candidates: list[dict[str, Any]] = [
            {
                "session_id": sb.session_id,
                "brief": sb.brief,
                "created_at": sb.created_at,
                "importance": sb.importance,
                "tags": list(getattr(sb, "tags", [])),
            }
            for sb in ctx.ram_index.values()
            if lo <= sb.created_at < hi
        ]

        # 3. SQL fallback when RAM returns nothing (evicted sessions)
        if not candidates and ctx.session_repo is not None:
            # Use a high internal limit so build_search_response sees the full count
            _SQL_SCAN_LIMIT = 200
            result = await ctx.session_repo.search_by_time_window(lo, hi, _SQL_SCAN_LIMIT)
            if result.is_ok():
                candidates = result.unwrap() or []
            else:
                logger.warning("ctx_search SQL fallback failed: %s", result)

        # 4. Apply additional filters on top
        tag_set = set(tags) if tags else set()
        filtered: list[dict[str, Any]] = [
            r for r in candidates
            if (not tag_set or tag_set.issubset(set(r.get("tags", []))))
            and (importance is None or r.get("importance") == importance)
        ]

        # 5. Enrich each result with human-readable time
        for r in filtered:
            enrich_with_time(r)

        # 6. Build tiered response (full / warning / compact)
        response = build_search_response(filtered, total_matched=len(filtered))

        return response

    # ── PLAN A legacy: tag-only RAM scan ─────────────────────────────────────
    if not tags:
        raise ValueError(
            "ctx_search requires at least one tag when exact_time is not provided. "
            "Provide tags=[] together with exact_time for time-only search."
        )

    now = time.time()
    tag_set = set(tags)
    results = [
        sb for sb in ctx.ram_index.values()
        if tag_set.issubset(set(sb.tags))
        and (importance is None or sb.importance == importance)
        and (age is None or age_signal(sb.created_at, now) == age)
    ]
    results.sort(key=lambda x: x.score, reverse=True)
    if len(results) < limit and ctx.persistence:
        # RAM holds a small part of the memory; the rest comes from disk, newest first.
        known = {sb.session_id for sb in results}
        stored = await ctx.persistence.list_sessions_by_tags(tags, _TAG_SCAN_LIMIT, importance)
        results += [
            sb for sb in stored
            if sb.session_id not in known
            and (age is None or age_signal(sb.created_at, now) == age)
        ]
    return results[:limit]


async def ctx_full(
    session_id: str,
    ctx: SystemContext,
    max_chars: int = 20000
) -> dict[str, Any] | None:
    """Load full session record via session_repo including content_full.

    Truncates content_full to max_chars to prevent token bloat in agent contexts.
    """
    if not ctx.session_repo:
        return None

    data, error = await ctx.session_repo.load_full(session_id)
    if error is not None:
        return None

    # Apply truncation guard to content_full
    if data and data.get("content_full"):
        content = data["content_full"]
        if len(content) > max_chars:
            data["content_full"] = content[:max_chars] + "\n...[truncated]"

    await signal_use(session_id, ctx)
    return data


async def ctx_anchors(
    ctx: SystemContext,
    anchor_type: str | None = None,
    session_id: str | None = None,
    limit: int = 20,
    project_id: str | None = None,
    cross_project: bool = False,
) -> list[dict[str, Any]]:
    """Read anchors from RAM index (subconscious layer).

    Returns full anchor objects without embedding blobs.
    """
    anchor_index = getattr(ctx, "anchor_index", None)
    if anchor_index is None:
        return []

    if anchor_type:
        anchors = anchor_index.query_by_type(anchor_type)
    else:
        anchors = anchor_index.all()

    if session_id:
        anchors = [a for a in anchors if a.session_id == session_id]

    if project_id is not None and not cross_project:
        ram_index = getattr(ctx, "ram_index", {})
        anchors = [
            a for a in anchors
            if getattr(ram_index.get(a.session_id), "project_id", None) in (None, project_id)
        ]

    anchors.sort(key=lambda a: a.last_accessed_at, reverse=True)

    result: list[dict[str, Any]] = []
    for a in anchors[:limit]:
        result.append({
            "anchor_id": a.anchor_id,
            "session_id": a.session_id,
            "anchor_type": a.anchor_type,
            "brief": a.brief,
            "key_facts": a.key_facts,
            "flags": a.flags,
            "decay_level": a.decay_level,
            "access_count": a.access_count,
            "last_accessed_at": a.last_accessed_at,
            "t_rel": a.t_rel,
            "created_at": a.created_at,
        })

    return result


async def ctx_precision(
    ctx: SystemContext,
    precision_type: str | None = None,
    importance: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Read precision artifacts from Repository."""
    if not ctx.precision_repo:
        return []

    result, error = await ctx.precision_repo.list_entries(
        precision_type=precision_type,
        importance=importance,
        limit=limit
    )
    if error is not None:
        return []

    return result


async def ctx_recent(
    ctx: SystemContext,
    days: float = 7.0,
    by: str = "created",
    limit: int = 20,
    project_id: str | None = None,
    cross_project: bool = False,
    after: str | None = None,
    before: str | None = None,
) -> list[dict[str, Any]]:
    """Return sessions observed or accessed within the last N days, or between two dates."""
    import time as _time

    window = _window(after, before)
    if ctx.session_repo:
        results, error = await ctx.session_repo.load_recent(days, by, limit, *([window] if window else []))
        if error is None:
            if project_id is not None and not cross_project:
                results = [
                    r for r in results
                    if r.get("project_id") in (None, project_id)
                ]
            return results

    # LEGACY mode fallback: scan ram_index directly
    start, end = window or (_time.time() - days * 86400, float("inf"))
    candidates = [
        sb for sb in ctx.ram_index.values()
        if start <= sb.created_at < end and _match_project(sb, project_id, cross_project)
    ]
    # by='accessed' → approximate via score (no last_use_ts in RAM)
    candidates.sort(key=lambda x: x.created_at, reverse=True)
    results = candidates[:limit]

    return results



async def ctx_active(ctx: SystemContext) -> dict[str, Any]:
    """Return the current active context summary (bridge) for the agent.

    Not offered to agents; answers adapters from before an update.
    
    Includes active_variables and urgency_active (v1.3).
    """
    # 1. Intent Summary (Dynamic)
    # Pull from most recent session in RAM or default
    sessions = sorted(ctx.ram_index.values(), key=lambda x: x.created_at, reverse=True)
    intent_summary = sessions[0].brief if sessions else "No active sessions."
    
    # 2. Urgency Active
    urgency_active = sorted(
        [item for item in ctx.urgency_index.values() if not item.get("expired", False)],
        key=lambda x: x.get("deadline_ts", 0) or 9999999999
    )
    
    # 3. Active Variables (Critical/Principle)
    active_vars = [
        f"{k}: {v.brief}" for k, v in ctx.ram_index.items() 
        if v.importance in ("critical", "principle")
    ][:9]
    
    res = {
        "intent_summary": intent_summary,
        "active_variables": active_vars,
        "urgency_active": urgency_active
    }
    
    # Log tool call (v1.0 spec)

    # Working RSS of the daemon process (cheap: single /proc read via cached psutil).
    # This is the "working set" figure shown by watch/status; swap-aware totals
    # (all processes + zswap) are computed by tools/watch.py, not here.
    try:
        import psutil
        res["ram_mb"] = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except Exception:
        res["ram_mb"] = 0.0
    res["session_count"] = len(ctx.ram_index)

    return res
