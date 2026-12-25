"""Mnemostroma Core subsystems
Contains bootstrap, lifecycle, and monitoring logic extracted from main.py.
"""
# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiosqlite

from ..config import Config
from ..subconscious.anchor_index import AnchorIndex

logger = logging.getLogger(__name__)


@dataclass
class ModelRegistry:
    """Registry for ONNX models with manifest-driven loading.
    
    Embedding models managed via EnginePool — automatic deduplication
    by model path. Same path = same engine = no memory waste.
    Different paths = separate engines = automatic.
    
    Attributes:
        config: System configuration.
        _pool: Embedding engine pool (deduplicates by path).
        _ner: Zero-shot NER model (lazy).
        _reranker: Cross-encoder reranking model (lazy).
    """
    config: Config
    model_dir: Path | None = None
    _pool: Any = field(default=None, repr=False)
    _ner: Any = None
    _reranker: Any = None

    def __post_init__(self):
        from ..models.engine_pool import EnginePool
        self._pool = EnginePool(
            inter_threads=self.config.resources.onnx_inter_threads,
            intra_threads=self.config.resources.onnx_intra_threads,
        )

    def _resolve_model_path(self, path: str) -> str:
        """Resolve model path: if not absolute, resolve relative to ~/.mnemostroma/ or CWD."""
        p = Path(path)
        if p.is_absolute():
            return str(p)
        
        # User-mode: ~/.mnemostroma/<path>
        user_path = Path.home() / ".mnemostroma" / path
        if user_path.exists():
            return str(user_path)
            
        # Dev-mode or already correct: ./<path>
        return str(p)

    def _model_def(self, name: str) -> Any:
        manifest = getattr(self.config, "manifest", None)
        if manifest is None:
            raise RuntimeError(
                f"models manifest is missing (models_manifest.json not found); cannot load '{name}'"
            )
        m_def = manifest.active_models.get(name)
        if m_def is None:
            raise RuntimeError(f"models manifest has no '{name}' entry; cannot load '{name}'")
        return m_def

    @property
    def embedder(self) -> Any:
        """Session embedder — routed through pool."""
        m_def = self._model_def("session_embedder")
        m_def = m_def.__class__(
            path=self._resolve_model_path(m_def.path),
            query_prefix=m_def.query_prefix,
            tokenizer_path=self._resolve_model_path(m_def.tokenizer_path) if m_def.tokenizer_path else None,
            dim=m_def.dim,
            max_length=m_def.max_length,
            pooling=m_def.pooling,
            model_key=m_def.model_key,
            graph_optimization_level=m_def.graph_optimization_level,
            disable_prepacking=m_def.disable_prepacking,
        )
        return self._pool.get(m_def)

    @property
    def content_embedder(self) -> Any:
        """Content embedder — routed through pool.
        
        If manifest points to same model as session_embedder,
        pool returns the same engine instance (zero extra memory).
        """
        m_def = self._model_def("content_embedder")
        m_def = m_def.__class__(
            path=self._resolve_model_path(m_def.path),
            query_prefix=m_def.query_prefix,
            tokenizer_path=self._resolve_model_path(m_def.tokenizer_path) if m_def.tokenizer_path else None,
            dim=m_def.dim,
            max_length=m_def.max_length,
            pooling=m_def.pooling,
            model_key=m_def.model_key,
            graph_optimization_level=m_def.graph_optimization_level,
            disable_prepacking=m_def.disable_prepacking,
        )
        return self._pool.get(m_def)

    @property
    def ner(self) -> Any:
        """Lazy load GLiNER."""
        if self._ner is None:
            from ..models.ner_observer import GLiNERObserver
            m_def = self._model_def("ner")
            if not m_def.tokenizer_path:
                raise RuntimeError("models manifest entry 'ner' has no tokenizer_path")
            path = self._resolve_model_path(m_def.path)
            tok_path = self._resolve_model_path(m_def.tokenizer_path)
            self._ner = GLiNERObserver(
                path,
                tok_path,
                engine=m_def.engine,
                entity_types=m_def.entity_types,
                graph_optimization_level=m_def.graph_optimization_level,
                disable_prepacking=m_def.disable_prepacking,
            )
        return self._ner

    @property
    def reranker(self) -> Any:
        """Lazy load Reranker."""
        if self._reranker is None:
            from ..models.reranker import TinyBERTReranker
            m_def = self._model_def("reranker")
            if not m_def.tokenizer_path:
                raise RuntimeError("models manifest entry 'reranker' has no tokenizer_path")
            path = self._resolve_model_path(m_def.path)
            tok_path = self._resolve_model_path(m_def.tokenizer_path)
            self._reranker = TinyBERTReranker(path, tok_path)
        return self._reranker

    def close(self):
        """Release all engine resources."""
        if self._pool:
            self._pool.close_all()
        logging.getLogger(__name__).info("ModelRegistry.close | all engines released")


@dataclass
class SystemContext:
    """Global system context passed to all components.
    
    Attributes:
        config: System configuration.
        ram_index: Current sessions in RAM Hot/Warm layers.
        session_index: MatrixSearch index for session vectors.
        content_index: MatrixSearch index for content vectors.
        db: Active SQLite connection.
        models: Registry for ONNX models.
        metrics: Dictionary for system metrics and telemetry.
        sid_to_id: Mapping from session_id to matrix row label.
        id_to_sid: Mapping from matrix row label to session_id.
    """
    config: Config
    ram_index: dict[str, Any] = field(default_factory=dict)
    session_index: Any | None = None
    content_index: Any | None = None
    db: aiosqlite.Connection | None = None
    models: ModelRegistry | None = None
    metrics: dict[str, Any] = field(default_factory=dict)

    id_to_sid: dict[int, str] = field(default_factory=dict)
    sid_to_id: dict[str, int] = field(default_factory=dict)

    # Content label mappings for content_index
    id_to_cid: dict[int, str] = field(default_factory=dict)
    cid_to_id: dict[str, int] = field(default_factory=dict)

    # Content Management
    content: Optional['ContentManager'] = None

    #: Embedding of the most recent search/query intent.
    #: Passed to observer_pipeline() as intent_vector so new sessions
    #: can compute relevance = dot(session_embedding, current_intent).
    #: None when no search has been performed — relevance defaults to 0.5.
    current_intent_vector: Any | None = None

    # Memory Management
    dissolver: Optional['Dissolver'] = None
    consolidation: Optional['ConsolidationWorker'] = None

    # Infrastructure
    persistence: Optional['PersistenceLayer'] = None
    log_writer: Optional['LogWriter'] = None
    session_repo: Any | None = None     # Active SessionPort adapter (legacy/shadow/new)
    precision_repo: Any | None = None   # Active PrecisionPort adapter
    anchor_repo: Any | None = None      # Active AnchorPort adapter

    # v1.1 / v1.3 extensions
    urgency_index: dict[str, Any] = field(default_factory=dict)
    pending_updates: asyncio.Queue = field(default_factory=asyncio.Queue)
    _next_session_label: int = 0
    _next_content_label: int = 0

    # Index concurrency lock — search+add must be atomic
    index_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # Lifecycle step_log
    step_logs: dict[str, list[dict]] = field(default_factory=dict)
    step_counters: dict[str, int] = field(default_factory=dict)

    # Pending emotions awaiting entity binding (Memory Model v2 § 5.2)
    pending_emotions: list[Any] = field(default_factory=list)

    # Anchor vectors for marker() classification — pre-warmed at bootstrap (§ 2.3)
    anchor_vectors: dict[str, Any] = field(default_factory=dict)

    # Onboarding calibration collector
    calibration: Any | None = None

    # Experience Layer index
    experience_index: Any | None = None

    # Feedback Loop
    feedback_tracker: Optional['ImplicitFeedbackTracker'] = None
    
    # Urgency Pulse cache (session_id -> last known level)
    urgency_level_cache: dict[str, str] = field(default_factory=dict)

    # ONNX model memory baseline. `onnx_baseline_mb` holds the *process* part only
    # (interpreter, indices, caches); model weights are tracked separately by
    # models.footprint, because they load and unload lazily. Use
    # `onnx_baseline_total_mb` wherever the boundary between evictable and
    # non-evictable memory is needed — see Dissolver._maybe_evict.
    onnx_baseline_mb: float = 0.0
    onnx_baseline_ready: bool = False

    # Session Closure Trigger cooldown
    closure_cooldown_until: float = 0.0

    # Last user message text (Phase 11.A/G)
    last_message_text: str = ""

    # GAP 2: Session IDs injected into last LLM prompt — consumed by ImplicitFeedbackTracker
    _last_injected_ids: list[str] = field(default_factory=list)

    # Phase 11.A/C: Associative Surfacing + Anchor Guardian queues
    surfaced_queue: list[Any] = field(default_factory=list)
    subconscious_signals: list[Any] = field(default_factory=list)
    conflict_warnings: list[Any] = field(default_factory=list)
    recently_warned: dict[str, float] = field(default_factory=dict)  # anchor_id → timestamp

    # Phase 11.E: Open Loop Detector
    open_loops_queue: list[Any] = field(default_factory=list)
    recently_looped: dict[str, float] = field(default_factory=dict)  # anchor_id → timestamp

    # Phase 11.D: Precision Guard
    # key: (type, context_tag) → {value, session_id, stored_at}
    precision_ram: dict[tuple, dict[str, Any]] = field(default_factory=dict)
    precision_warnings: list[Any] = field(default_factory=list)

    # session_id -> labels of its chunk vectors (E-2, D2). Separate from sid_to_id,
    # which stays 1:1 and holds the summary vector's label.
    sid_to_chunk_labels: dict[str, list[int]] = field(default_factory=dict)

    # subconscious anchors
    anchor_index: Optional['AnchorIndex'] = field(default_factory=lambda: AnchorIndex(max_capacity=1000))

    def set_onnx_baseline(self) -> None:
        """Snapshot the non-model part of RSS as the eviction baseline.

        Model weights already loaded are subtracted: they are accounted for by
        models.footprint and would otherwise be counted twice once a model is
        released and re-loaded.
        """
        try:
            import os

            import psutil

            from ..models import footprint
            rss = psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024
            models_mb = footprint.total_mb()
            if models_mb > rss:
                # Should not happen: tracked model memory cannot exceed process RSS.
                # Clamping silently would zero the baseline and make eviction fire on
                # every check, so say it out loud instead.
                logging.getLogger("mnemostroma.ctx").warning(
                    "baseline mismatch | models=%.1f MB > rss=%.1f MB — clamping to 0",
                    models_mb, rss,
                )
            self.onnx_baseline_mb = max(0.0, rss - models_mb)
            self.onnx_baseline_ready = True
            logging.getLogger("mnemostroma.ctx").info(
                "ONNX baseline set: process=%.1f MB models=%.1f MB total=%.1f MB",
                self.onnx_baseline_mb, models_mb, self.onnx_baseline_total_mb,
            )
        except Exception as e:
            logging.getLogger("mnemostroma.ctx").warning(
                f"Failed to set ONNX baseline: {e} — RAM-based eviction disabled"
            )

    @property
    def onnx_baseline_total_mb(self) -> float:
        """Non-evictable memory: process baseline plus currently loaded models.

        Follows lazy loading and unloading, so eviction is never asked to free
        memory that belongs to model weights.
        """
        try:
            from ..models import footprint
            return self.onnx_baseline_mb + footprint.total_mb()
        except Exception:
            return self.onnx_baseline_mb

    def get_session_label(self, session_id: str) -> int:
        """Get existing or assign new deterministic label for session vector."""
        if session_id in self.sid_to_id:
            return self.sid_to_id[session_id]
        label = self._next_session_label
        self._next_session_label += 1
        return label

    def allocate_chunk_label(self, session_id: str) -> int:
        """Assign one more index label to a session, for a chunk vector (E-2, D2).

        `sid_to_id` stays 1:1 and keeps pointing at the summary vector — it is what
        the rest of the code means by "the session's label". Chunk labels only ever
        need the reverse direction, and `id_to_sid` already provides it: search
        deduplicates by session_id (`memory/search.py:55`), so several labels for one
        session collapse into one result on their own.
        """
        label = self._next_session_label
        self._next_session_label += 1
        self.id_to_sid[label] = session_id
        self.sid_to_chunk_labels.setdefault(session_id, []).append(label)
        return label

    def release_session_labels(self, session_id: str) -> list[int]:
        """Forget every label of a session — summary and chunks alike.

        Returns the labels that were dropped. Leaving chunk labels behind would keep
        evicted text answering searches, which is exactly the failure the summary
        label cleanup was written to prevent.
        """
        dropped: list[int] = []
        label = self.sid_to_id.pop(session_id, None)
        if label is not None:
            self.id_to_sid.pop(label, None)
            dropped.append(label)
        for chunk_label in self.sid_to_chunk_labels.pop(session_id, []):
            self.id_to_sid.pop(chunk_label, None)
            dropped.append(chunk_label)
        return dropped

    def get_content_label(self, content_id: str) -> int:
        """Get existing or assign new deterministic label for content vector."""
        if content_id in self.cid_to_id:
            return self.cid_to_id[content_id]
        label = self._next_content_label
        self._next_content_label += 1
        return label

    async def sync(self, checkpoint_mode: str = "PASSIVE") -> dict:
        """Force-flush all pending RAM→SQLite writes and WAL checkpoint.

        Use before agent handoff, cloud sync, or graceful shutdown.
        Returns stats dict: {flushed_sessions, wal_pages, checkpoint_mode}.
        """
        from ..tools.bridge import ctx_sync
        return await ctx_sync(self, checkpoint_mode=checkpoint_mode)

    async def load(self, session_id: str):
        """Lazy-load a session from cold SQLite storage into RAM+HNSW.

        Returns SessionBrief if found, None otherwise.
        Idempotent: if already in RAM, returns immediately.
        """
        from ..tools.bridge import ctx_load
        return await ctx_load(session_id, self)

    def __post_init__(self):
        pass
