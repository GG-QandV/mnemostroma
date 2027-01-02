# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import logging
import os as _os
import sys
import threading
import time as _time
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from mnemostroma.storage.log_writer import LogWriter


def _atomic_write_text(path: Path, text: str) -> None:
    """Атомарная запись короткого файла: читатель никогда не видит пустой/рваный.

    Нужна heartbeat-файлу: прямой write_text = truncate+write, watchdog мог
    поймать пустой файл и засчитать ложный stale.
    """
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        _os.fsync(f.fileno())
    tmp.replace(path)

_SESS_DIAG_KEY_ = ""  # watermark anchor — injected per-tester by issue_build.py

_HEARTBEAT_FILE     = Path.home() / ".mnemostroma" / "daemon.heartbeat"
_HEARTBEAT_INTERVAL = 1.0   # seconds
_LOOP_DRIFT_LIMIT   = 5.0   # seconds — loop_monitor threshold
_OBSERVE_TIMEOUT    = 60.0  # seconds — one exchange must not hold up the ones behind it

from .config import Config
from .core import ModelRegistry, SystemContext

# Model loaders now managed by ModelRegistry
from .feedback.implicit import ImplicitFeedbackTracker
from .integration.proxy import ConductorProxy, MemoryBlock
from .memory.consolidation import ConsolidationWorker
from .memory.daemon_metrics import PulseWriter, StatusWriter
from .memory.dissolver import EVICT_ABOVE, PRINCIPLES_KEPT, Dissolver
from .memory.hnsw import init_content_index, init_session_index
from .memory.session_index import urgency_item
from .observer.principles import learn_rules
from .storage.content_manager import ContentManager
from .storage.log_writer import LogWriter
from .storage.persistence import PersistenceLayer
from .core.recent_problems import install as install_recent_problems
from .core.recent_problems import recent_problems
from .core.redact import mask_secrets
from .core.tasks import spawn
from .storage.sqlite import DatabaseManager, check_anchor_schema, init_db
from .tool_args import validate_tool_args

logger = logging.getLogger("mnemostroma.conductor")

class Conductor:
    """System orchestrator for Mnemostroma.
    
    Handles startup, shutdown, piping interactions, and wiring of all components.
    """
    def __init__(self):
        self.ctx: SystemContext | None = None
        self.proxy: ConductorProxy | None = None
        self._last_observe_at: float = 0.0
        self._last_activity: float = 0.0  # monotonic
        self._dreamer_task: asyncio.Task | None = None
        self._gateway_server: Any | None = None
        self._sse_task: asyncio.Task | None = None
        self._http_task: asyncio.Task | None = None
        self._http_read_task: asyncio.Task | None = None
        self._opencode: Any = None  # OpencodeReader, if capture is on
        self._hints: Any = None  # ToolHints, made at the first request
        self._loops: list[asyncio.Task] = []  # endless background loops, cancelled in stop()
        self._pulse_writer: PulseWriter | None = None
        self.db_manager: DatabaseManager | None = None
        self._status_writer: StatusWriter | None = None
        self._backup_worker: Any | None = None
        self._started_at: float | None = None  # monotonic
        self._stopping: bool = False
        self._stopped: bool = False
        self._observer_tasks: set[asyncio.Task] = set()

    async def start(
        self, 
        config_path: str | Path = "config.json",
        db_path: str | Path = "mnemostroma.db",
        model_dir: str | Path = "models"
    ) -> SystemContext:
        """Initialize the entire system.
        
        Orchestration steps:
        1. Load Config.
        2. Init SQLite and DatabaseManager.
        3. Init HNSW Indices.
        4. Load ONNX Models (Registry).
        5. Setup Content Branch.
        6. Start Workers (Consolidation, Flush).
        
        Returns:
            SystemContext: Fully initialized global context.
        """
        self._started_at = _time.monotonic()
        install_recent_problems()
        logger.info("Starting Mnemostroma Conductor...")
        self._start_heartbeat_thread()
        
        # 1. Config
        config = Config.load(Path(config_path))
        self._validate_resource_config(config)
        
        # 2. Storage
        db = await init_db(Path(db_path), config=config)
        self.db_manager = DatabaseManager(db, config)
        db_manager = self.db_manager
        await db_manager.start()
        
        # B0.5: Dimension Migration (Wipe stale embeddings if 768 -> 384 mismatch)
        await db_manager.check_embedding_dim(config.search.embedding_dim)
        # B0.5b: Embedder Migration (same dim, different model — e5 -> granite).
        # Refuses to wipe while session texts survive; asks for re-embedding instead.
        await db_manager.check_embedding_model()
        # B0.6: Experience schema migration (adds emotion columns if missing — v1.4)
        await db_manager.check_experience_schema()
        # B0.7: Anchor t_rel migration (adds t_rel column if missing — v1.6 §5.1)
        await check_anchor_schema(db)
        
        # 2.5 Logging (v1.0 spec) — skipped when logging.enabled: false
        logs_path = config.logging.db_path
        log_writer = None
        if config.logging.enabled:
            log_writer = LogWriter(logs_path)
            await log_writer.start()
        
        # 3. Memory Indices (matrix cosine search — ADR-002)
        session_index = init_session_index(config)
        content_index = init_content_index(config)

        # 4. Models — fully delegated to ModelRegistry's lazy loading (Phase 7 fix)
        model_registry = ModelRegistry(config=config, model_dir=Path(model_dir))

        # 5. Global Context
        self.ctx = SystemContext(
            config=config,
            db=db,
            session_index=session_index,
            content_index=content_index,
            models=model_registry
        )
        # Wire references
        persistence = PersistenceLayer(db_manager)
        self.ctx.persistence = persistence
        self.ctx.log_writer = log_writer
        self.ctx.content = ContentManager(self.ctx)
        self.ctx.dissolver = Dissolver(self.ctx)

        # Phase 2: SessionRepo Wiring
        repo_mode = config.storage.session_repo
        if repo_mode in ("new", "shadow"):
            from .adapters.sqlite.anchor_repo import AnchorRepo
            from .adapters.sqlite.precision_repo import PrecisionRepo
            from .adapters.sqlite.session_repo import SessionRepo
            self.ctx.session_repo = SessionRepo(db_manager)
            self.ctx.precision_repo = PrecisionRepo(db_manager)
            self.ctx.anchor_repo = AnchorRepo(db_manager)
            logger.info("SessionRepo mode: ACTIVE (adapters-only)")
        else:
            self.ctx.session_repo = None # Legacy/PersistenceLayer only
            self.ctx.precision_repo = None
            self.ctx.anchor_repo = None
            logger.info("SessionRepo mode: LEGACY (PersistenceLayer direct)")

        # Provide ctx to db_manager for log_event access
        persistence.wire_ctx(self.ctx)
        await persistence.start()
        
        # ADR-002: validate pipeline_width does not exceed available ONNX threads
        pw = config.search.pipeline_width
        oit = config.resources.onnx_inter_threads
        if pw > oit:
            logger.warning(
                f"config: pipeline_width={pw} > onnx_inter_threads={oit} — "
                "parallel ONNX calls will contend for threads; reduce pipeline_width or increase onnx_inter_threads"
            )

        # B01: Cold Bootstrap Hydration (SQLite -> RAM Index & HNSW)
        # Must happen BEFORE starting workers to avoid race conditions
        await self._hydrate_indices(self.ctx)

        # B01.5: Pre-warm anchor vectors (marker § 2.3) — eliminates first-request latency spike
        await self._warmup_anchor_vectors(self.ctx)
        await learn_rules(self.ctx)

        # B01.7: Force-load NER + Reranker, then snapshot ONNX baseline for Dissolver
        await self._warmup_models(self.ctx)
        self.ctx.set_onnx_baseline()
        if config.security.verify_models_on_bootstrap:
            spawn(self._verify_models(Path(model_dir)), "verify_models")

        # B02: Wire ImplicitFeedbackTracker (feedback_loop_v1.5.md § 4)
        self.ctx.feedback_tracker = ImplicitFeedbackTracker(self.ctx)

        # Onboarding: passive calibration collector (no-op if already calibrated)
        if config.calibration.enabled and not config.calibration.calibration_complete:
            from .observer.calibration import CalibrationCollector
            self.ctx.calibration = CalibrationCollector(self.ctx, config_path=str(config_path))

        # Experience Layer
        if config.experience.layer_enabled:
            from .memory.experience import ExperienceIndex
            exp_index = ExperienceIndex(
                signal_threshold=config.experience.intuition_fire_threshold,
                maturity_apprentice=config.experience.maturity_apprentice,
                maturity_practitioner=config.experience.maturity_practitioner,
                maturity_expert=config.experience.maturity_expert,
                maturity_master=config.experience.maturity_master,
                vecs_cap=getattr(config.experience, "evaluator_vecs_cap", 50),
            )
            rows = await persistence.load_experience()
            exp_index.load(rows)
            # Evaluator v1.5 vector hydration (guarded until BRIEF A storage lands)
            _load_vecs = getattr(persistence, "load_experience_vectors", None)
            n_vecs = 0
            if _load_vecs:
                vec_rows = await _load_vecs()
                exp_index.load_vectors(vec_rows, expected_dim=config.search.embedding_dim)
                n_vecs = len(vec_rows)
            self.ctx.experience_index = exp_index
            logger.info(f"Experience Layer loaded: {len(rows)} clusters, {n_vecs} vectors")
        
        # Integration Proxy
        self.proxy = ConductorProxy(self.ctx)
        
        # 6. Workers
        await self.ctx.dissolver.start()
        self.ctx.consolidation = ConsolidationWorker(self.ctx)
        await self.ctx.consolidation.start()

        # 6.6 Daemon metrics writers (pulse.json + status.json for external monitoring)
        self._pulse_writer = PulseWriter(self.ctx)
        self._status_writer = StatusWriter(self.ctx)
        self._backup_worker = None
        if hasattr(self.ctx.config, "storage"):
            from .core.backup import BackupWorker
            self._backup_worker = BackupWorker(self.ctx)
            # Store db_path for BackupWorker
            self.ctx.db_path = str(db_path)

        await self._pulse_writer.start()
        await self._status_writer.start()
        if self._backup_worker:
            await self._backup_worker.start()

        # 6.5 Dreamer (Stage D — idle-triggered anchor reassessment)
        dreamer_cfg = getattr(config, 'dreamer', None)
        if dreamer_cfg and dreamer_cfg.enabled:
            from .subconscious.dreamer import Dreamer
            dreamer = Dreamer(conductor=self, ctx=self.ctx)
            await dreamer.start()
            self._dreamer_task = dreamer
        
        # Initial Bootstrap Log

        # B03: Health Check Log (v1.0 spec — Point #17)
        try:
            import os

            import psutil
            _rss = psutil.Process(os.getpid()).memory_info().rss
            _ram_mb = round(_rss / 1024 / 1024, 2)
        except Exception:
            _ram_mb = -1.0
        
        # Heartbeat + loop monitor + outbox worker
        self._stopping = False
        self._loops += [
            spawn(self._loop_monitor(), "loop_monitor"),
            spawn(self._outbox_worker(), "outbox_worker"),
            spawn(self._cleanup_loop(), "outbox_cleanup"),
            spawn(self._release_idle_ner(), "ner_idle"),
        ]

        # UI Auto-start
        if config.ui.tray_enabled:
            self._start_tray_detached()

        if config.gateway and config.gateway.enabled:
            from mnemostroma.gateway.server import GatewayServer
            self._gateway_server = GatewayServer(
                config.gateway, ctx=self.ctx, proxy=self.proxy, db=self.db_manager.db,
            )
            await self._gateway_server.start()

        logger.info("Mnemostroma system bootstrap complete.")
        return self.ctx

    async def _hydrate_indices(self, ctx: SystemContext):
        """Reconstruct matrix search index and RAM maps from SQLite (Cold Bootstrap)."""
        logger.info("Starting index hydration from SQLite...")

        # 1. Hydrate Metadata (ram_index) — capped at what the dissolver would keep
        window = ctx.config.resources.session_window_size
        hyd_limit = getattr(ctx.config.resources, "hydration_session_limit", 500)
        effective_limit = min(hyd_limit, int(window * EVICT_ABOVE))

        briefs = await ctx.persistence.get_all_session_briefs(
            limit=effective_limit, principles=int(window * PRINCIPLES_KEPT))
        for sb in briefs:
            ctx.ram_index[sb.session_id] = sb

        logger.info(f"ram_index hydration: {len(briefs)} sessions loaded "
                    f"(limit={effective_limit}, window={window})")

        # 1b. Urgent things (dissolver §11): live deadlines are loaded among the first
        now = _time.time()
        for sb in briefs:
            if (sb.deadline_ts or 0) > now and not sb.urgency_expired and (item := urgency_item(sb, now)):
                ctx.urgency_index[sb.session_id] = item
        logger.info(f"Urgent list restored: {len(ctx.urgency_index)} live deadlines")

        # 2. Hydrate session matrix
        model_def = ctx.config.manifest.active_models.get("session_embedder") if ctx.config.manifest else None
        expected_dim = model_def.dim if model_def and model_def.dim else ctx.config.search.embedding_dim

        embeddings = await ctx.persistence.get_all_embeddings(expected_dim)

        if not embeddings:  # content and anchors below are still loaded
            logger.info("Hydration: No embeddings found in DB.")

        vectors = []
        labels = []
        for sid, vec in embeddings:
            label = ctx.get_session_label(sid)
            ctx.id_to_sid[label] = sid
            ctx.sid_to_id[sid] = label
            vectors.append(vec.astype('float32'))
            labels.append(label)

        # Chunk vectors (E-2, D2): the second level of the index. Loaded after the
        # summaries so their labels continue the same sequence.
        chunk_rows = []
        if hasattr(ctx.persistence, "get_all_chunk_vectors"):
            chunk_rows = await ctx.persistence.get_all_chunk_vectors(expected_dim)

        chunks_loaded = 0
        for sid, _chunk_index, vec in chunk_rows:
            if sid not in ctx.sid_to_id:
                continue  # no summary vector: the session is not in the index
            chunk_label = ctx.allocate_chunk_label(sid)
            vectors.append(vec.astype('float32'))
            labels.append(chunk_label)
            if sid in ctx.ram_index:  # for the others search reads the brief from disk
                ctx.ram_index[sid].chunk_vectors.append(vec)
            chunks_loaded += 1

        if vectors:
            ctx.session_index.add_items(vectors, labels)
        # max + 1, not len(): chunk labels make the sequence longer than the number of
        # sessions, and a count here would hand out labels that are already in use.
        ctx._next_session_label = max(labels) + 1 if labels else 0

        logger.info(f"Hydration complete: {len(embeddings)} sessions restored, "
                    f"{chunks_loaded} chunk vectors. next_label={ctx._next_session_label}")

        # 3. Hydrate content matrix
        content_model_def = ctx.config.manifest.active_models.get("content_embedder") if ctx.config.manifest else None
        content_dim = content_model_def.dim if content_model_def and content_model_def.dim else ctx.config.search.embedding_dim

        content_embeddings = await ctx.persistence.get_all_content_embeddings(content_dim)

        if content_embeddings:
            c_vectors = []
            c_labels = []
            for content_id, version, vec in content_embeddings:
                key = f"{content_id}_{version}"
                label = ctx.get_content_label(key)
                ctx.id_to_cid[label] = key
                ctx.cid_to_id[key] = label
                c_vectors.append(vec.astype('float32'))
                c_labels.append(label)

            ctx.content_index.add_items(c_vectors, c_labels)
            logger.info(f"Content hydration: {len(content_embeddings)} vectors restored.")
        else:
            logger.info("Content hydration: no content embeddings found.")

        # 4. Hydrate Anchors (Subconscious Layer Stage A)
        if ctx.persistence:
            anchors = await ctx.persistence.load_anchors(limit=1000)
            for a in anchors:
                ctx.anchor_index.put(a)
            logger.info(f"Anchor hydration: {len(anchors)} anchors restored to subconscious RAM index.")


    async def _warmup_anchor_vectors(self, ctx) -> None:
        """Pre-encode anchor texts into ctx.anchor_vectors at bootstrap.

        Eliminates first-request latency spike and race condition under
        pipeline_width=4. No-op if embedder is unavailable (tests / offline).
        """
        from .observer.marker import ANCHORS
        embedder = ctx.models.embedder if ctx.models else None
        if embedder is None:
            logger.info("Anchor warmup skipped: no embedder available.")
            return

        vectors: dict = {}
        for label, anchor_text in ANCHORS.items():
            try:
                vec = await embedder.aencode(anchor_text)
                v = np.array(vec, dtype=np.float32).flatten()
                norm = np.linalg.norm(v)
                if norm > 1e-9:
                    v = v / norm
                vectors[label] = v
            except Exception as e:
                logger.warning(f"Anchor warmup: failed to encode '{label}': {e}")

        ctx.anchor_vectors = vectors
        logger.info(f"Anchor warmup complete: {len(vectors)}/{len(ANCHORS)} vectors ready.")

    async def _warmup_models(self, ctx: SystemContext) -> None:
        """Force-load NER and Reranker so ONNX baseline reflects full model footprint."""
        try:
            _ = ctx.models.ner
        except Exception as e:
            logger.warning(f"NER warmup failed: {e}")
        try:
            _ = ctx.models.reranker
        except Exception as e:
            logger.warning(f"Reranker warmup failed: {e}")

    async def stop(self, reason: str = "api_call"):
        """Shutdown the system and save state. Safe to call more than once."""
        if self._stopped:
            return
        self._stopped = True
        self._stopping = True

        # Stop Gateway server before other transports
        if self._gateway_server:
            await self._gateway_server.stop()

        # Stop embedded HTTP servers — close client connections cleanly
        for server_task in (self._http_task, self._sse_task, self._http_read_task):
            if server_task and not server_task.done():
                server_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(server_task), timeout=5.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
        # F-1: conductor.shutdown telemetry — fired before teardown sequence
        try:
            import os as _ps_os

            import psutil as _ps
            _ram_mb_stop = round(
                _ps.Process(_ps_os.getpid()).memory_info().rss / 1024 / 1024, 2
            )
        except Exception:
            _ram_mb_stop = -1.0
        if self.ctx and self.ctx.log_writer:
            await asyncio.sleep(0.1)
        await asyncio.sleep(1)  # last pass for outbox_worker
        for loop_task in self._loops:
            loop_task.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)

        if self.ctx:
            logger.info("Stopping Mnemostroma...")

            # Observations already acknowledged must reach the queues before they are flushed.
            if self._observer_tasks:
                _, pending = await asyncio.wait(set(self._observer_tasks), timeout=10.0)
                if pending:
                    logger.warning("Shutdown: %d observer task(s) still running", len(pending))
            
            # B4: Synchronous flush of all ctx.step_logs without build_process_vec
            if getattr(self.ctx, "step_logs", None) and self.ctx.persistence:
                for sid, logs in list(self.ctx.step_logs.items()):
                    if logs:
                        await self.ctx.persistence.insert_session_steps(list(logs))
                self.ctx.step_logs.clear()
                if hasattr(self.ctx, "step_counters"):
                    self.ctx.step_counters.clear()
                logger.info("Flushed step_logs on shutdown.")

            if self._pulse_writer:
                await self._pulse_writer.stop()
            if self._status_writer:
                await self._status_writer.stop()
            if self._backup_worker:
                await self._backup_worker.stop()
            # Everything that writes goes first; the queue is flushed after the last writer.
            if self.ctx.dissolver:
                await self.ctx.dissolver.stop()
            if self.ctx.consolidation:
                await self.ctx.consolidation.stop()
            if self._dreamer_task:
                await self._dreamer_task.stop()
            if self.ctx.persistence:
                await self.ctx.persistence.stop()
            if self.ctx.log_writer:
                await self.ctx.log_writer.stop()
            if self.ctx.db:
                await self.ctx.db.close()
            logger.info("Mnemostroma shutdown complete.")

    async def inject(self, user_message: str, max_tokens: int = 600, include_tools: bool = True) -> MemoryBlock:
        """Inject memory context for the LLM prompt.
        
        Delegates to the ConductorProxy to generate an XML memory block 
        based on the user's latest message and current active session state.
        """
        if not self.proxy:
            raise RuntimeError("Conductor not started. Call start() first.")
        return await self.proxy.inject(user_message, max_tokens, include_tools)
        
    async def observe(
        self, session_id: str, text: str,
        role: str | None = None, project_id: str | None = None,
        observed_at: float | None = None,
    ) -> asyncio.Task:
        """Pass an agent output transcript to the active Observer pipeline."""
        if not self.ctx:
            raise RuntimeError("Conductor not started. Call start() first.")

        import time as _time
        self._last_observe_at = _time.time()

        from .observer.pipeline import observer_pipeline
        task = asyncio.create_task(
            observer_pipeline(
                text, session_id, self.ctx,
                intent_vector=self.ctx.current_intent_vector,
                role=role, project_id=project_id, observed_at=observed_at,
            )
        )
        task.add_done_callback(self._handle_task_exception)
        self._observer_tasks.add(task)
        task.add_done_callback(self._observer_tasks.discard)
        return task

    def start_readers(self) -> None:
        """Read the history of opencode.

        Only the daemon calls this: another conductor, with its own database, would move
        the mark of the daemon and the exchanges would never reach its memory.
        """
        options = self.ctx.config.opencode
        if options.capture:
            from mnemostroma.integration.opencode_reader import OpencodeReader
            self._opencode = OpencodeReader(
                self.observe_and_store, _HEARTBEAT_FILE.with_name("opencode_reader.json"),
                exclude=options.exclude_directories,
            )
            self._loops.append(spawn(self._opencode.run(), "opencode_reader"))

    async def observe_and_store(self, session_id: str, text: str, **fields: Any) -> None:
        """Observe and return once the result is on disk: the caller may then forget its copy.

        Raises what the observer raised, or TimeoutError. Repeating the same exchange is
        safe, the record is keyed by the session id.
        """
        if fields.get("role") == "tool":
            from mnemostroma.observer.tool_results import store_tool_result
            await asyncio.wait_for(store_tool_result(self.ctx, session_id, text), _OBSERVE_TIMEOUT)
        else:
            task = await self.observe(session_id, text, **fields)
            await asyncio.wait_for(task, _OBSERVE_TIMEOUT)
        await self.ctx.persistence.flush()

    async def _verify_models(self, model_dir: Path) -> None:
        """Say so if a model file is not the published one. Does not hold up the start."""
        from .models.integrity import differing_files
        try:
            wrong = await asyncio.to_thread(differing_files, model_dir)
        except (OSError, ValueError) as e:
            logger.warning("Model files not verified: %r", e)
            return
        if wrong:
            logger.error("Model files differ from the published ones: %s. If you did not replace them, run "
                         "'mnemostroma install-models --force'", ", ".join(wrong))
        else:
            logger.info("Model files verified")

    def is_idle(self) -> bool:
        """True if no observe() call for longer than dreamer.idle_threshold_min."""
        if not self.ctx or self._last_observe_at == 0.0:
            return False
        import time as _time
        cfg = getattr(self.ctx.config, 'dreamer', None)
        threshold_sec = (cfg.idle_threshold_min if cfg else 5) * 60
        return (_time.time() - self._last_observe_at) >= threshold_sec

    def _handle_task_exception(self, task: asyncio.Task):
        """Unified callback to catch background observer failures."""
        if task.cancelled():
            return
        try:
            exc = task.exception()
            if exc:
                logger.error(f"Observer task failed: {exc}", exc_info=exc)
        except asyncio.InvalidStateError:
            pass

    # ── Heartbeat thread ──────────────────────────────────────────────
    def _start_heartbeat_thread(self) -> None:
        def _beat():
            while not self._stopping:
                try:
                    _atomic_write_text(_HEARTBEAT_FILE, str(int(_time.time())))
                except Exception as e:  # a stale heartbeat makes the watchdog suspicious
                    logger.warning("Heartbeat not written: %r", e)
                _time.sleep(_HEARTBEAT_INTERVAL)
        t = threading.Thread(target=_beat, daemon=True, name="mnemostroma-hb")
        t.start()

    # ── Loop monitor ──────────────────────────────────────────────────
    async def _loop_monitor(self) -> None:
        """Report a pause of the event loop. It runs in that loop, so by now the pause is
        over: ending the daemon here would only lose its queue. The watchdog ends a hang."""
        while True:
            t0 = _time.monotonic()
            await asyncio.sleep(3)
            drift = _time.monotonic() - t0 - 3
            if drift > _LOOP_DRIFT_LIMIT:
                logger.warning(f"Event loop was blocked for {drift:.1f}s")

    # ── Outbox worker ─────────────────────────────────────────────────
    async def _outbox_worker(self) -> None:
        MAX_RETRY = 3
        while True:
            try:
                rows = await self.ctx.persistence.outbox_pending(limit=20)
                for row in rows:
                    if row["retry"] >= MAX_RETRY:
                        await self.ctx.persistence.outbox_mark(row["id"], "failed")
                        continue
                    try:
                        await self.observe_and_store(
                            row["session_id"], row["text"], role=row["role"],
                            project_id=row["project_id"], observed_at=row["observed_at"],
                        )
                        await self.ctx.persistence.outbox_mark(row["id"], "done")
                    except Exception as e:
                        logger.warning(f"Outbox retry {row['id']}: {e!r}")
                        await self.ctx.persistence.outbox_mark(
                            row["id"], "pending", retry=row["retry"] + 1
                        )
            except Exception as e:
                logger.error(f"Outbox worker error: {e}")
            await asyncio.sleep(0.5)

    # ── Cleanup loop ──────────────────────────────────────────────────
    async def _release_idle_ner(self, check_every: float = 60) -> None:
        """The NER model takes about 300 MB and is needed only while somebody is writing."""
        idle = self.ctx.config.resources.ner_idle_unload_min * 60
        if idle <= 0:
            return
        loop = asyncio.get_running_loop()
        while not self._stopping:
            await asyncio.sleep(check_every)
            try:
                await loop.run_in_executor(None, self.ctx.models.release_idle_ner, idle)
            except Exception as e:
                logger.warning("the idle NER model was not released: %s", e)

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(86400)
            n = await self.ctx.persistence.outbox_cleanup(older_than_days=7)
            if n:
                logger.info(f"Outbox cleanup: {n} records removed")

    # ── dispatch() ────────────────────────────────────────────────────
    async def dispatch(self, name: str, args: dict):
        ctx = self.ctx
        if ctx is None:
            raise RuntimeError("Conductor not started")
        validate_tool_args(name, args)

        if name == "daemon_status":  # internal: the health probes, the tray, `watch`; touches no tool
            errors, warnings = recent_problems.count()
            idle = _time.monotonic() - self._last_activity if self._last_activity else None
            return {
                "session_count": len(ctx.ram_index),
                "ram_mb": round(psutil.Process().memory_info().rss / (1024 * 1024), 1),
                "idle_sec": idle, "errors": errors, "warnings": warnings,
                "opencode": self._opencode.status() if self._opencode else None,
            }
        if name == "tool_hints":  # internal: the adapters, after the answer of a tool
            if self._hints is None:
                from mnemostroma.tools.hints import ToolHints
                self._hints = ToolHints(ctx)
            return {"text": await self._hints.text(args["tool"], args["query"], args.get("seen") or [],
                                                   args.get("projects") or [])}
        if name != "ctx_active":  # the health probes of adapters from before an update
            self._last_activity = _time.monotonic()

        # READ
        if name == "ctx_help":
            help_text = (
                "## Mnemostroma Tools Guide\n\n"
                "| Tool | When to use |\n"
                "|---|---|\n"
                "| `ctx_semantic` | **DEFAULT.** Find past context by meaning/topic. "
                "Use this FIRST. For a question about a time (yesterday, on 14 December) "
                "pass the dates in `after` and `before`. (~0.2s) |\n"
                "| `ctx_anchors` | Find explicit decisions, deadlines, or constraints. "
                "(<1ms) |\n"
                "| `ctx_search` | Find sessions by exact tags (e.g. 'bug', 'docs'). "
                "(<1ms) |\n"
                "| `ctx_full` | Retrieve the FULL verbatim text of a session. "
                "Heavy call, use only for exact code/quotes. |\n"
                "| `ctx_bridge` | Call this BEFORE ending your turn if work is "
                "unfinished or a decision was made. |\n"
                "| `content_search` | Find documentation or code snippets in the "
                "Content Branch. |\n"
                "| `ctx_recent` | See what happened in the last N days, or between the dates "
                "`after` and `before`. |\n\n"
                "**MANDATORY RULE:** Never claim you don't have context without "
                "trying `ctx_semantic` first."
            )
            return {"guide": help_text}
        if name == "ctx_semantic":
            from mnemostroma.tools.read import ctx_semantic
            return await ctx_semantic(query=args["query"], ctx=ctx,
                                      top_n=args.get("top_n", 5),
                                      project_id=args.get("project_id"),
                                      cross_project=args.get("cross_project", False),
                                      after=args.get("after"), before=args.get("before"))
        if name == "ctx_get":
            from mnemostroma.tools.read import ctx_get
            return await ctx_get(args["session_id"], ctx)
        if name == "ctx_active":
            from mnemostroma.tools.read import ctx_active
            return await ctx_active(ctx)
        if name == "ctx_search":
            from mnemostroma.tools.read import ctx_search
            return await ctx_search(tags=args["tags"], ctx=ctx,
                                    importance=args.get("importance"),
                                    age=args.get("age"),
                                    limit=args.get("limit", 10))
        if name == "ctx_full":
            from mnemostroma.tools.read import ctx_full
            return await ctx_full(args["session_id"], ctx)
        if name == "ctx_anchors":
            from mnemostroma.tools.read import ctx_anchors
            return await ctx_anchors(ctx=ctx,
                                     anchor_type=args.get("anchor_type"),
                                     session_id=args.get("session_id"),
                                     limit=args.get("limit", 20),
                                     project_id=args.get("project_id"),
                                     cross_project=args.get("cross_project", False))
        if name == "ctx_precision":
            from mnemostroma.tools.read import ctx_precision
            return await ctx_precision(ctx=ctx,
                                       precision_type=args.get("precision_type"),
                                       importance=args.get("importance"),
                                       limit=args.get("limit", 20))
        if name == "ctx_recent":
            from mnemostroma.tools.read import ctx_recent
            return await ctx_recent(ctx=ctx, days=args.get("days", 7.0),
                                    by=args.get("by", "created"),
                                    limit=args.get("limit", 20),
                                    project_id=args.get("project_id"),
                                    cross_project=args.get("cross_project", False),
                                    after=args.get("after"), before=args.get("before"))
        # DISABLED write tools — API minimization 2026-04-28
        # if name == "ctx_urgent":
        #     from mnemostroma.tools.write import ctx_urgent
        #     return await ctx_urgent(ctx, hours_ahead=args.get("hours_ahead", 72.0))
        #
        # # WRITE
        # if name == "ctx_expire":
        #     from mnemostroma.tools.write import ctx_expire
        #     await ctx_expire(args["session_id"], ctx)
        #     return {"expired": True}
        # if name == "save_content":
        #     from mnemostroma.tools.write import save_content
        #     return await save_content(
        #         content_id   = args["content_id"],
        #         text         = args["text"],
        #         ctx          = ctx,
        #         content_type = args.get("content_type"),
        #         session_id   = args.get("session_id"),
        #         tags         = args.get("tags"),
        #         why_changed  = args.get("why_changed"),
        #     )
        if name == "observe":
            await self.observe(
                args["session_id"], args["text"],
                role=args.get("role"), project_id=args.get("project_id"),
                observed_at=args.get("observed_at"),
            )
            return {"ok": True}
        if name == "observe_raw":
            from mnemostroma.memory.session_index import RawObservation
            if self.db_manager is not None:
                self.db_manager.queue_write(
                    RawObservation(
                        session_id=args["session_id"],
                        role=args.get("role", ""),
                        text=mask_secrets(args["text"]),
                    )
                )
            return {"ok": True, "mode": "raw"}
        if name == "observe_user":
            return {"ok": True}  # accepted from older clients; observe() records the message

        # PROXY ROUTES
        if name == "outbox_put":
            row_id = await ctx.persistence.outbox_put(
                args["session_id"], args["text"], args.get("project_id"),
                role=args.get("role"), observed_at=args.get("observed_at"),
            )
            return {"queued": True, "id": row_id}
        if name == "inject":
            from mnemostroma.integration.proxy import ConductorProxy
            block = await ConductorProxy(ctx).inject(
                user_message=args.get("user_message", ""),
            )
            return block.context

        # CONTENT
        if name == "content_search":
            from mnemostroma.tools.content import content_search
            return await content_search(query=args["query"], ctx=ctx,
                                        project_id=args.get("project_id"),
                                        status=args.get("status", "active"),
                                        top_k=args.get("top_k") or 5)
        # DISABLED content_get — API minimization 2026-04-28
        # if name == "content_get":
        #     from mnemostroma.tools.content import content_get
        #     return await content_get(args["content_id"], ctx,
        #                              version=args.get("version"))
        if name == "content_raw":
            from mnemostroma.tools.content import content_raw
            return await content_raw(args["content_id"], ctx,
                                     version=args.get("version"))
        if name == "content_history":
            from mnemostroma.tools.content import content_history
            return await content_history(args["content_id"], ctx)

        # ADMIN
        if name == "ctx_load":
            from mnemostroma.tools.admin import ctx_load
            return await ctx_load(args["session_id"], ctx)
        if name == "ctx_bridge":
            from mnemostroma.tools.admin import ctx_bridge
            # Pass handoff args through — dropping them here was the P-F bug:
            # the route is documented write-capable, the payload was silently lost.
            return await ctx_bridge(
                ctx,
                accomplished=args.get("accomplished"),
                decisions=args.get("decisions"),
                next_step=args.get("next_step"),
            )

        raise ValueError(f"Unknown tool: {name!r}")

    def _validate_resource_config(self, config: Config):
        """Validate resource parameters against hardware/budget constraints.
        
        Logs WARNING if session_window_size is likely to exceed the allocated
        ram_budget_mb. A small window is no problem: 1000 briefs take about 2 MB.
        """
        try:
            res = config.resources
            window = res.session_window_size
            budget = res.ram_budget_mb
            
            # Heuristic: ~1.5 MB per hot session (embedding + overhead)
            max_rec = int(budget / 1.5)
            
            if window > max_rec:
                logger.warning(
                    f"config: session_window_size={window} exceeds estimated capacity "
                    f"for {budget}MB budget (recommended ≤{max_rec})"
                )
        except Exception as e:
            logger.debug(f"Config validation skipped: {e}")

    def _start_tray_detached(self) -> None:
        """Manage the tray icon via systemd user service."""
        if sys.platform != "linux":
            return
        import subprocess
        async def _delayed_start():
            await asyncio.sleep(5)
            try:
                logger.info("Ensuring Mnemostroma Tray UI is running via systemd...")
                # --no-block: the tray is ordered after the daemon. If the daemon is being stopped, its
                # start waits for the stop, and a daemon waiting for the start would be killed.
                subprocess.run(
                    ["systemctl", "--user", "--no-block", "start", "mnemostroma-ui"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False
                )
            except Exception as e:
                logger.warning(f"Failed to trigger tray service: {e}")

        self._loops.append(spawn(_delayed_start(), "tray_start"))
