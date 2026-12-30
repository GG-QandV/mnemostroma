# SPDX-License-Identifier: FSL-1.1-MIT
from dataclasses import dataclass, field
from typing import Any

import numpy as np

DEFAULT_EMBEDDING_MODEL = "multilingual-e5-small"


def embedding_model_key(config: Any) -> str:
    """Name of the active session embedder; stored with every vector it makes."""
    manifest = getattr(config, "manifest", None)
    models = getattr(manifest, "active_models", None)
    definition = models.get("session_embedder") if isinstance(models, dict) else None
    return getattr(definition, "model_key", None) or DEFAULT_EMBEDDING_MODEL


def age_signal(created_at: float, now: float) -> str:
    """fresh / actual / stale / archive by age in days."""
    age_days = (now - created_at) / 86400
    if age_days > 90:
        return "archive"
    if age_days > 30:
        return "stale"
    if age_days > 7:
        return "actual"
    return "fresh"


@dataclass
class RawObservation:
    """Raw observation queued for async SQLite write.

    Created via dispatch("observe_raw", ...),
    queued via DatabaseManager.queue_write(), and flushed to the
    raw_observations table by the single-writer worker task — never
    on the caller's event loop.
    """
    session_id: str
    role: str
    text: str


@dataclass
class SessionBrief:
    """Single session in RAM memory index.
    
    Represents the compressed form of one agent session: brief summary,
    tags, importance level, Score, and dissolution resolution.
    
    Attributes:
        session_id: Unique session identifier.
        brief: Compressed summary, max 50 chars.
        tags: Semantic tags extracted by Observer, max 7.
        importance: Level: background/important/critical/principle.
        score: Ranking score = α×R + β×T + γ×I.
        resolution: Dissolution level 0.05–1.0, managed by Dissolver.
        created_at: Creation timestamp (UTC).
        use_count: Frequency of retrieval in active context.
        conflict_flag: Indicates semantic dissonance with other sessions.
        urgency: Level: none/deadline_h/deadline_d/deadline_w.
        deadline_ts: Optional deadline timestamp.
        urgency_active: Whether urgency policy is currently applied.
        urgency_expired: Whether the deadline has passed.
        layer: Current memory layer: RAM_HOT, RAM_WARM, etc.
        embedding: Vector representation (512d MRL).
        implicit_score: Feedback-driven quality score (0.0-1.0).
    """
    session_id: str
    brief: str
    tags: list[str]
    importance: str
    score: float
    resolution: float
    created_at: int
    project_id: str | None = None
    conflict_flag: bool = False
    urgency: str = "none"
    deadline_ts: int | None = None
    urgency_expired: bool = False
    bare_entity: bool = False
    embedding_model_version: str = DEFAULT_EMBEDDING_MODEL
    
    layer: str = "RAM_HOT"
    embedding: np.ndarray | None = None
    implicit_score: float = 0.5
    # Usage history (feedback signals); persisted, so eviction and restarts keep it.
    use_count: int = 0
    deep_use_count: int = 0
    last_use_ts: int | None = None
    # Emotion intensity linked to this session (0.0 = no emotion; used in eviction v2)
    intensity: float = 0.0

    # Content Branch classification (set by Observer PersistStep)
    # Values: "content" | "research" | "context" | None (unclassified)
    session_type: str | None = None

    # Full content text (set by Observer PersistStep from pctx.event.text)
    content_full: str | None = None
    # Source role for the session (user/agent, set by Observer from pctx.event.role)
    event_role: str | None = None

    # Vectors of the chunks this session's text was split into (E-2, D2). Kept in RAM
    # so that rebuilding the index after eviction restores them: they live in SQLite
    # too, but a rebuild is synchronous and cannot go to disk, and a rebuilt index
    # without them would silently stop matching anything below the summary level.
    # ~768 bytes per chunk, a few per session — cheap next to what they buy.
    chunk_vectors: list = field(default_factory=list)


def urgency_item(sb: SessionBrief, now: float) -> dict | None:
    """The entry of ``ctx.urgency_index`` for a session; None if it has no deadline."""
    if sb.urgency == "none" or not sb.deadline_ts:
        return None
    return {
        "value": sb.brief,
        "session_id": sb.session_id,
        "deadline_ts": sb.deadline_ts,
        "hours_left": round((sb.deadline_ts - now) / 3600, 1),
        "urgency": sb.urgency,
        "importance": sb.importance,
        "tags": sb.tags,
        "expired": sb.urgency_expired,
    }
