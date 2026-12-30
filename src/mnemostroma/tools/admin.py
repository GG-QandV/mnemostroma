# SPDX-License-Identifier: FSL-1.1-MIT
"""Administrative tools for Mnemostroma system monitoring and maintenance."""
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from ..core import SystemContext
from ..core.redact import mask_secrets
from ..memory.growth_forecast import GrowthForecast
from ..memory.session_index import SessionBrief, embedding_model_key

logger = logging.getLogger("mnemostroma.tools.admin")

async def ctx_status(ctx: SystemContext) -> dict[str, Any]:
    """Retrieve current system status and resource metrics.
    
    Returns:
        Dict containing counts for RAM index, matrix search vectors, and DB info.
    """
    import psutil
    process = psutil.Process()
    ram_mb = process.memory_info().rss / (1024 * 1024)
    
    stats = {
        "timestamp": time.time(),
        "ram_mb_usage": round(ram_mb, 2),
        "ram_index_count": len(ctx.ram_index),
        "urgency_count": len(ctx.urgency_index),
        "session_index": {
            "count": ctx.session_index.get_current_count() if ctx.session_index else 0,
            "max_elements": ctx.session_index.get_max_elements() if ctx.session_index else 0,
        },
        "content_index": {
            "count": ctx.content_index.get_current_count() if ctx.content_index else 0,
        },
        "metrics": ctx.metrics
    }
    
    # Log the status check
    
    return stats

async def ctx_sync(ctx: SystemContext) -> bool:
    """Force flush all pending updates to SQLite.

    Ensures that high-priority decisions are committed to disk immediately.
    """
    start = time.time()
    try:
        if ctx.persistence:
            await ctx.persistence.flush()
        
        # Matrix index persistence (no-op by default — numpy grows in RAM)
        pass
            
        latency = (time.time() - start) * 1000
        return True
    except Exception as e:
        logger.error(f"Sync failed: {e}")
        return False

async def ctx_dump(ctx: SystemContext, target_dir: str | None = None) -> str:
    """Dump the entire Hot/Warm layer state to a JSON file for debugging.
    
    Args:
        target_dir: Directory to save the dump. Defaults to user home .mnemostroma/dumps.
    """
    if not target_dir:
        target_dir = str(Path.home() / ".mnemostroma" / "dumps")
        
    os.makedirs(target_dir, exist_ok=True)
    filename = f"dump_{int(time.time())}.json"
    filepath = os.path.join(target_dir, filename)
    
    # Extract serializable data
    dump_data = {
        "metadata": {
            "timestamp": time.time(),
            "version": "1.5",
        },
        "ram_index": {
            sid: {
                "brief": sb.brief,
                "importance": sb.importance,
                "created_at": sb.created_at,
                "tags": sb.tags,
                "conflict_flag": sb.conflict_flag
            } for sid, sb in ctx.ram_index.items()
        },
        "urgency": ctx.urgency_index,
        "metrics": ctx.metrics
    }
    
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(dump_data, f, indent=4, ensure_ascii=False)
        
    return filepath


async def ctx_evict(ctx: SystemContext, n: int = 10) -> int:
    """Internal utility - delegate to Dissolver. NOT an MCP tool.

    Single source of truth: all eviction logic lives in Dissolver.
    Returns number of sessions actually evicted.
    """
    if not getattr(ctx, 'dissolver', None):
        return 0
    before = len(ctx.ram_index)
    await ctx.dissolver.evict_n_oldest(n, reason="manual")
    return before - len(ctx.ram_index)


async def ctx_load(session_id: str, ctx: SystemContext):
    """Load an archived session from SQLite into RAM.

    Public wrapper over lazy_load_session. Use when a session referenced
    in search results is not in RAM (returned None from ctx_get).

    Returns:
        SessionBrief if found, None otherwise.
    """
    if session_id in ctx.ram_index:
        return ctx.ram_index[session_id]

    if ctx.db is None:
        return None

    from ..storage.lazy_loader import lazy_load_session
    sb = await lazy_load_session(session_id, ctx.db)
    if sb is None:
        return None

    ctx.ram_index[session_id] = sb
    label = ctx.get_session_label(session_id)
    ctx.sid_to_id[session_id] = label
    ctx.id_to_sid[label] = session_id

    return sb


async def ctx_growth(ctx: SystemContext) -> dict[str, Any]:
    """Analyse session growth rate and project storage capacity.

    Queries SQLite for historical counts and measures file size on disk.
    Latency: <10ms (aggregate queries on small metadata table).
    """
    result: dict[str, Any] = {
        "sessions_total": 0,
        "sessions_today": 0,
        "sessions_week": 0,
        "sessions_month": 0,
        "db_size_mb": 0.0,
        "logs_size_mb": 0.0,       # ← ADD
        "total_size_mb": 0.0,      # ← ADD
        "db_growth_per_day_mb": None,
        "days_to_1gb": None,
        "days_to_10gb": None,
    }

    if ctx.db is None:
        return result

    now = int(time.time())
    day_ago   = now - 86400
    week_ago  = now - 7 * 86400
    month_ago = now - 30 * 86400

    try:
        async with ctx.db.execute("SELECT COUNT(*) FROM sessions") as cur:
            row = await cur.fetchone()
            result["sessions_total"] = row[0] if row else 0

        for key, cutoff in [
            ("sessions_today", day_ago),
            ("sessions_week",  week_ago),
            ("sessions_month", month_ago),
        ]:
            async with ctx.db.execute(
                "SELECT COUNT(*) FROM sessions WHERE created_at >= ?", (cutoff,)
            ) as cur:
                row = await cur.fetchone()
                result[key] = row[0] if row else 0

        # DB file path via PRAGMA database_list
        async with ctx.db.execute("PRAGMA database_list") as cur:
            pragma_rows = await cur.fetchall()
        db_path = None
        for pragma_row in pragma_rows:
            if pragma_row[1] == "main" and pragma_row[2]:
                db_path = pragma_row[2]
                break

        if db_path and os.path.exists(db_path):
            size_bytes = os.path.getsize(db_path)
            result["db_size_mb"] = round(size_bytes / (1024 * 1024), 2)

            # --- TASK 1: adding logs.db ---
            logs_path = Path.home() / ".mnemostroma" / "logs.db"
            logs_size_mb = round(os.path.getsize(logs_path) / (1024 * 1024), 2) if logs_path.exists() else 0.0
            result["logs_size_mb"] = logs_size_mb
            result["total_size_mb"] = round(result["db_size_mb"] + logs_size_mb, 2)
            # ---------------------------------

            # Growth rate: sessions_today * avg_session_size
            if result["sessions_total"] > 0 and result["db_size_mb"] > 0:
                avg_mb_per_session = result["db_size_mb"] / result["sessions_total"]
                daily_growth_mb = result["sessions_today"] * avg_mb_per_session
                result["db_growth_per_day_mb"] = round(daily_growth_mb, 4)
                if daily_growth_mb > 0:
                    result["days_to_1gb"]  = int((1024  - result["total_size_mb"]) / daily_growth_mb)
                    result["days_to_10gb"] = int((10240 - result["total_size_mb"]) / daily_growth_mb)

                # --- TASK 4: baseline validation ---
                if result["sessions_today"] > 0:
                    actual_kb = (daily_growth_mb * 1024) / result["sessions_today"]
                    deviation_pct = (actual_kb - 3.0) / 3.0 * 100
                    result["per_session_kb"] = round(actual_kb, 2)
                    if abs(deviation_pct) > 50:
                        result["baseline_status"] = "ANOMALY"
                    elif abs(deviation_pct) > 20:
                        result["baseline_status"] = "ELEVATED"
                    else:
                        result["baseline_status"] = "NORMAL"
                # ------------------------------------

        # --- GrowthForecast: two-model projection ---
        _logs_db = Path.home() / ".mnemostroma" / "logs.db"
        _history = await GrowthForecast.load_history(_logs_db, days_back=30)
        _forecast = GrowthForecast(_history)
        _best     = _forecast.best()
        _linear   = _forecast.linear()
        _exp      = _forecast.exponential()
        # --- end GrowthForecast ---

        result["forecast"] = {
            "best_model":       _best.model,
            "daily_rate_mb":    _best.daily_rate_mb,
            "days_to_1gb":      _best.days_to_1gb,
            "days_to_10gb":     _best.days_to_10gb,
            "r_squared":        _best.r_squared,
        }
        result["forecast_linear"] = {
            "daily_rate_mb": _linear.daily_rate_mb,
            "days_to_1gb":   _linear.days_to_1gb,
            "r_squared":     _linear.r_squared,
        }
        result["forecast_exp"] = {
            "daily_rate_mb": _exp.daily_rate_mb,
            "days_to_1gb":   _exp.days_to_1gb,
            "r_squared":     _exp.r_squared,
        }
        result["history_points"] = len(_history)

    except Exception as e:
        logger.error(f"ctx_growth: error: {e}")

    return result


async def ctx_pulse(ctx: SystemContext) -> dict[str, Any]:
    """Minimal system heartbeat — pure RAM, <0.01ms.

    Returns session count, process RSS, and RAM usage percentage
    relative to the configured RAM budget (if available).
    """
    sessions = len(ctx.ram_index)
    ram_mb = 0.0
    try:
        import psutil
        ram_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except ImportError as e:
        logger.debug("psutil unavailable, ram_mb will be 0: %s", e)
    except (psutil.Error, RuntimeError) as e:
        logger.debug("failed to read RSS, ram_mb will be 0: %s", e)

    # RAM budget from config (источник правды — ResourcesConfig.ram_budget_mb)
    budget_mb = float(ctx.config.resources.ram_budget_mb)
    ram_pct = round(ram_mb / budget_mb * 100, 1) if budget_mb > 0 else 0.0

    return {
        "sessions": sessions,
        "ram_mb": ram_mb,
        "ram_pct": ram_pct,
        "urgency_active": len([
            v for v in ctx.urgency_index.values() if not v.get("expired", False)
        ]) if hasattr(ctx, "urgency_index") else 0,
    }


def _normalize_handoff(accomplished: Any, decisions: Any, next_step: Any) -> dict[str, Any] | None:
    """Normalize ctx_bridge write args. None -> nothing to write (empty = no handoff)."""
    def _as_list(v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [v] if v.strip() else []
        if isinstance(v, (list, tuple)):
            return [str(x) for x in v if str(x).strip()]
        return [str(v)]

    acc = _as_list(accomplished)
    dec = _as_list(decisions)
    nxt = str(next_step).strip() if next_step is not None else ""
    if not acc and not dec and not nxt:
        return None
    return {"accomplished": acc, "decisions": dec, "next_step": nxt}


def _bridges_path(ctx: SystemContext) -> Path:
    """bridges.jsonl lives next to the main DB (fallback pattern: core/backup.py:135-138)."""
    db = getattr(ctx, "db_path", None) or str(Path.home() / ".mnemostroma" / "mnemostroma.db")
    return Path(str(db)).expanduser().parent / "bridges.jsonl"


def _append_bridge(ctx: SystemContext, handoff: dict[str, Any]) -> str:
    """Append one handoff line to bridges.jsonl (append mode — never truncate)."""
    path = _bridges_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "ctx_bridge",
        **handoff,
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(mask_secrets(json.dumps(line, ensure_ascii=False)) + "\n")
    return str(path)


def _handoff_text(handoff: dict[str, Any]) -> str:
    """Flatten the handoff into the text that gets embedded and stored."""
    parts = []
    if handoff["accomplished"]:
        parts.append("Accomplished: " + "; ".join(handoff["accomplished"]))
    if handoff["decisions"]:
        parts.append("Decisions: " + "; ".join(handoff["decisions"]))
    if handoff["next_step"]:
        parts.append("Next step: " + handoff["next_step"])
    return " | ".join(parts)


async def _index_handoff(ctx: SystemContext, handoff: dict[str, Any]) -> str | None:
    """Variant 2 (P-F): make the handoff a first-class session in memory.

    Reuses the Observer path, nothing new invented:
    - embed: same call as observer/steps/embed_step.py:61-62 (no manual
      prefix -> same vector space as regular sessions);
    - label maps + index_lock: tools/bridge.py:74-80 (ctx_load pattern);
    - window eviction: tools/bridge.py:88 _evict_lowest_score;
    - persistence: persist_step.py:455-457 enqueue_session; the embedding
      column (storage/sqlite.py:1224-1245) lets conductor._hydrate_indices
      (conductor.py:306) rebuild it after a restart.

    Returns session_id, or None when degraded (no embedder/index — the JSONL
    line is already written; degradation is logged, never silent, and never
    fails the whole call).
    """
    models = getattr(ctx, "models", None)
    embedder = getattr(models, "embedder", None)
    index = getattr(ctx, "session_index", None)
    if embedder is None or index is None:
        logger.warning("ctx_bridge handoff not indexed: no embedder/session_index")
        return None

    text = mask_secrets(_handoff_text(handoff))
    try:
        raw = await embedder.aencode(text)
    except Exception as e:
        logger.error("ctx_bridge handoff embed failed: %s", e)
        return None
    vec = np.asarray(raw, dtype=np.float32).flatten()

    session_id = f"bridge-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    sb = SessionBrief(
        session_id=session_id,
        brief=mask_secrets(f"handoff: {handoff['next_step']}".rstrip() or "handoff")[:50],
        tags=["handoff", "bridge"],
        importance="critical",
        score=0.85,
        resolution=1.0,
        created_at=int(time.time()),
        embedding=vec,
        embedding_model_version=embedding_model_key(ctx.config),
        content_full=text,
        event_role="agent",
        session_type="context",
    )

    from .bridge import _evict_lowest_score
    window = ctx.config.resources.session_window_size
    if len(ctx.ram_index) >= window:
        _evict_lowest_score(ctx)

    async with ctx.index_lock:
        label = ctx.get_session_label(session_id)
        index.add_items([vec], [label])
        ctx.id_to_sid[label] = session_id
        ctx.sid_to_id[session_id] = label

    ctx.ram_index[session_id] = sb
    if getattr(ctx, "persistence", None) is not None:
        ctx.persistence.enqueue_session(sb)

    return session_id


async def ctx_bridge(
    ctx: SystemContext,
    accomplished: Any = None,
    decisions: Any = None,
    next_step: Any = None,
) -> dict[str, Any]:
    """Generate a structured handoff packet for the next agent.

    Unlike ctx_inject (which builds XML for the current agent's prompt),
    ctx_bridge returns a structured dict with everything the next agent
    needs to continue work without losing context.

    When accomplished/decisions/next_step are given (non-empty after
    normalization), the handoff is also appended to bridges.jsonl and the
    response carries handoff_saved (path) or handoff_error — the write is
    never silent. Without those args the call is a pure read (legacy).

    Returns:
        Dict with: intent_summary, active_variables, last_decisions,
                   open_issues, urgency_active, ram_sessions,
                   last_session_summary (session_id, created_at, summary) if
                   an idle period has already produced one
                   (+ handoff_saved / handoff_error when writing).
    """
    sessions = sorted(ctx.ram_index.values(), key=lambda x: x.created_at, reverse=True)

    intent_summary = sessions[0].brief if sessions else "No active sessions."

    active_variables: list[str] = [
        f"[{sb.importance}] {sb.brief}"
        for sb in sessions
        if sb.importance in ("critical", "principle")
    ][:9]

    last_decisions: list[str] = [
        sb.brief for sb in sessions
        if sb.importance in ("critical", "important")
    ][:5]

    open_issues: list[str] = [
        sb.brief for sb in sessions if sb.conflict_flag
    ][:5]

    urgency_active = sorted(
        [v for v in ctx.urgency_index.values() if not v.get("expired", False)],
        key=lambda x: x.get("deadline_ts") or 9999999999,
    ) if hasattr(ctx, "urgency_index") else []

    result = {
        "intent_summary": intent_summary,
        "active_variables": active_variables,
        "last_decisions": last_decisions,
        "open_issues": open_issues,
        "urgency_active": urgency_active[:3],
        "ram_sessions": len(ctx.ram_index),
    }

    persistence = getattr(ctx, "persistence", None)
    if persistence is not None:
        try:
            last_summary = await persistence.get_last_session_summary()
        except Exception as e:  # the rest of the packet is still useful
            logger.warning("ctx_bridge: last session summary not read: %s", e)
        else:
            if last_summary:
                result["last_session_summary"] = last_summary

    # Write path (the route is documented as the single write-capable one —
    # http_read_adapter.py:39): persist the agent's handoff, visible in the
    # response either way (handoff_saved / handoff_error — never silent).
    handoff = _normalize_handoff(accomplished, decisions, next_step)
    handoff_written = False
    if handoff is not None:
        try:
            result["handoff_saved"] = _append_bridge(ctx, handoff)
            handoff_written = True
        except Exception as e:
            logger.error("ctx_bridge handoff write failed: %s", e)
            result["handoff_saved"] = None
            result["handoff_error"] = str(e)[:200]
        if handoff_written:
            # Variant 2: index the handoff so the next session finds it via
            # ctx_search(tags=["handoff"]) / ctx_semantic. None = degraded.
            result["handoff_session_id"] = await _index_handoff(ctx, handoff)

    return result
