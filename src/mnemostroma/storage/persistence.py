# SPDX-License-Identifier: FSL-1.1-MIT
"""PersistenceLayer — formal interface for the disk memory layer.

Encapsulates all SQLite access behind two explicit write paths:

  Path 1 — enqueue_session():  queued, 5-second batch cycle.
            Sessions can tolerate up to 5-second loss on crash.

  Path 2 — save_anchor() / save_experience() / null_content_full():
            guaranteed immediate await.
            These are sacred writes — NEVER lost, pipeline blocks until done.

Also provides:
  - Hydration reads for WorkingMemory bootstrap (startup only)
  - flush() / sync() for explicit drain + WAL checkpoint
"""
import asyncio
import logging
from typing import TYPE_CHECKING, Any

from ..core.redact import mask_secrets

if TYPE_CHECKING:
    from .sqlite import DatabaseManager

logger = logging.getLogger("mnemostroma.persistence")


class PersistenceLayer:
    """Disk memory layer interface.

    Single point of contact between WorkingMemory components
    (pipeline, consolidation, dreamer, dissolver) and SQLite storage.
    Eliminates direct DatabaseManager coupling and hasattr guards.

    Args:
        db_manager: Initialized DatabaseManager backend.
    """

    def __init__(self, db_manager: "DatabaseManager") -> None:
        self._db = db_manager

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the background flush worker."""
        await self._db.start()
        await self._ensure_outbox()

    async def stop(self) -> None:
        """Gracefully stop worker and flush remaining queue."""
        await self._db.stop()

    def wire_ctx(self, ctx: Any) -> None:
        """Wire SystemContext into the backend for log_event access.

        Called by Conductor after ctx is fully initialised.
        """
        self._db.ctx = ctx

    # ------------------------------------------------------------------
    # Write path 1 — queued session writes (5-sec batch, loss ≤5s OK)
    # ------------------------------------------------------------------

    def enqueue_session(self, sb: Any) -> None:
        """Add a SessionBrief to the async flush queue.

        Non-blocking. On QueueFull logs ERROR and increments
        ctx.metrics['dropped_sessions'] (RAM⊆DISK violated).
        """
        self._db.queue_write(sb)

    # ------------------------------------------------------------------
    # Write path 2 — guaranteed immediate writes (NEVER lost)
    # ------------------------------------------------------------------

    async def save_anchor(self, anchor: Any) -> None:
        """Persist anchor to SQLite immediately.

        Sacred write: pipeline blocks until committed.
        Anchors must never be lost — they are the permanent entity layer.
        """
        await self._db.save_anchor(anchor)

    async def save_experience(
        self,
        tag: str,
        session_count: int,
        score_sum: float,
        conflict_count: int,
        last_updated: int,
        emotion_positive: int = 0,
        emotion_negative: int = 0,
        emotion_intensity_sum: float = 0.0,
    ) -> None:
        """Persist experience cluster to SQLite immediately.

        Sacred write: experience markers encode success/failure patterns
        and must not be lost.
        """
        await self._db.upsert_experience(
            tag=tag,
            session_count=session_count,
            score_sum=score_sum,
            conflict_count=conflict_count,
            last_updated=last_updated,
            emotion_positive=emotion_positive,
            emotion_negative=emotion_negative,
            emotion_intensity_sum=emotion_intensity_sum,
        )

    async def null_content_full(self, session_id: str) -> None:
        """Nullify content_full at Skeleton level (decay_level >= 2).

        Sacred write: executed immediately, caller blocks until committed.
        Reduces storage footprint for long-lived unused sessions once
        their anchor descends to Skeleton dissolution level.
        """
        await self._db.db.execute(
            "UPDATE sessions SET content_full = NULL WHERE session_id = ?",
            (session_id,),
        )
        await self._db.db.commit()

    # ------------------------------------------------------------------
    # Flush / sync
    # ------------------------------------------------------------------

    async def flush(self) -> None:
        """Drain the pending session queue immediately.

        Safe to call while worker is running. Used by:
        - Dissolver before eviction (guarantee persistence before RAM wipe)
        - SIGUSR1 handler (on-demand flush via CLI)
        - ctx_evict / admin tools
        """
        await self._db.flush()

    async def sync(self, checkpoint_mode: str = "PASSIVE") -> dict[str, Any]:
        """Force-flush queue then WAL checkpoint.

        Steps:
        1. Drain queue — wait until worker persists everything (timeout 10s).
        2. WAL checkpoint (PASSIVE = non-blocking, TRUNCATE = shutdown mode).

        Returns:
            dict: flushed_sessions, wal_pages, checkpoint_mode.
        """
        queue_size_before = self._db.queue.qsize()
        try:
            await asyncio.wait_for(self._db.queue.join(), timeout=10.0)
        except TimeoutError:
            logger.warning("PersistenceLayer.sync: queue drain timed out after 10s (partial flush)")

        wal_pages = -1
        try:
            async with self._db.db.execute(
                f"PRAGMA wal_checkpoint({checkpoint_mode})"
            ) as cur:
                row = await cur.fetchone()
                if row:
                    wal_pages = row[1] if len(row) > 1 else -1
        except Exception as e:
            logger.error(f"PersistenceLayer.sync: WAL checkpoint failed: {e}")

        stats = {
            "flushed_sessions": queue_size_before,
            "wal_pages": wal_pages,
            "checkpoint_mode": checkpoint_mode,
        }
        logger.info("PersistenceLayer.sync complete: %s", stats)
        return stats

    # ------------------------------------------------------------------
    # Hydration reads — startup only (WorkingMemory bootstrap)
    # ------------------------------------------------------------------

    async def get_all_session_briefs(self, limit: int | None = None, principles: int = 40) -> list[Any]:
        """Load session metadata for ram_index hydration (capped)."""
        return await self._db.get_all_session_briefs(limit=limit, principles=principles)

    async def get_all_embeddings(self, expected_dim: int) -> list[Any]:
        """Load all session embeddings for MatrixSearch hydration."""
        return await self._db.get_all_embeddings(expected_dim)

    async def get_all_chunk_vectors(self, expected_dim: int) -> list[Any]:
        """Load chunk vectors for the second level of the session index (E-2, D2)."""
        return await self._db.get_all_chunk_vectors(expected_dim)

    async def save_chunk_vectors(
        self, session_id: str, vectors: list, dim: int, model_version: str | None = None
    ) -> None:
        """Persist a session's chunk vectors, replacing whatever was there."""
        await self._db.save_chunk_vectors(session_id, vectors, dim, model_version)

    async def save_session_summary(
        self, session_id: str, summary: str, coverage: float, anchor_count: int, ts: int
    ) -> None:
        """Store the summary of a session, one per session."""
        await self._db.save_session_summary(session_id, summary, coverage, anchor_count, ts)

    async def get_last_session_summary(self) -> dict | None:
        """The newest stored session summary, or None."""
        return await self._db.get_last_session_summary()

    async def get_all_content_embeddings(self, expected_dim: int) -> list[Any]:
        """Load all content embeddings for content_index hydration."""
        return await self._db.get_all_content_embeddings(expected_dim)

    async def load_anchors(self, limit: int = 1000) -> list[Any]:
        """Load most-recently-accessed anchors for anchor_index hydration."""
        return await self._db.load_anchors(limit)

    async def load_experience(self) -> list[dict]:
        """Load all experience clusters for ExperienceIndex hydration."""
        return await self._db.load_experience()

    # ------------------------------------------------------------------
    # Point reads — on-demand cold load
    # ------------------------------------------------------------------

    async def get_session_by_id(self, session_id: str) -> Any | None:
        """Cold-load a single session from SQLite (ctx.load() path)."""
        return await self._db.get_session_by_id(session_id)

    async def search_session_words(
        self, match: str, limit: int, window: tuple[float, float] | None = None,
    ) -> list[tuple[str, float, str]]:
        """Sessions that contain the words, best first: (session_id, score, text)."""
        return await self._db.search_session_words(match, limit, window)

    async def session_ids_between(self, window: tuple[float, float]) -> set[str]:
        """Sessions made at ``window[0]`` or later and before ``window[1]``."""
        return await self._db.session_ids_between(window)

    async def count_sessions_with_words(self, stems: list[str]) -> dict[str, int]:
        """How many sessions contain each word (long ones: words that begin so)."""
        return await self._db.count_sessions_with_words(stems)

    async def load_decisions(self, max_chars: int) -> tuple[int, list[tuple]]:
        """(number of sessions, decisions with the start of their text)."""
        return await self._db.load_decisions(max_chars)

    async def get_session_texts(self, session_ids: list[str], max_chars: int) -> dict[str, str]:
        """Start of the full text of several sessions, by session id."""
        return await self._db.get_session_texts(session_ids, max_chars)

    async def get_sessions_by_ids(self, session_ids: list[str]) -> list[Any]:
        """Cold-load several sessions; ids that are not on disk are left out."""
        return await self._db.get_sessions_by_ids(session_ids)

    async def list_sessions_by_tags(
        self, tags: list[str], limit: int = 50, importance: str | None = None
    ) -> list[Any]:
        """Sessions on disk that have every one of ``tags``, newest first."""
        return await self._db.list_sessions_by_tags(tags, limit, importance)

    async def get_anchor(self, anchor_id: str) -> Any | None:
        """Load a single anchor by ID."""
        return await self._db.get_anchor(anchor_id)

    async def find_anchors_by_flags(self, **kwargs) -> list:
        """Disk search for anchors by flag patterns.

        Delegates to DatabaseManager.find_anchors_by_flags.
        See sqlite.py for full argument documentation.
        """
        return await self._db.find_anchors_by_flags(**kwargs)

    async def find_sessions_by_flags(self, **kwargs) -> list:
        """Disk search for sessions by field/tag patterns.

        Delegates to DatabaseManager.find_sessions_by_flags.
        See sqlite.py for full argument documentation.
        """
        return await self._db.find_sessions_by_flags(**kwargs)

    async def insert_session_steps(self, rows: list[dict]) -> None:
        await self._db.insert_session_steps(rows)

    async def load_session_steps(self, session_id: str) -> list[dict]:
        return await self._db.load_session_steps(session_id)

    async def insert_experience_vector(self, tag: str, charge: str, vec: bytes, dim: int, w0: float, ts: int, cap: int) -> None:
        await self._db.insert_experience_vector(tag, charge, vec, dim, w0, ts, cap)

    async def load_experience_vectors(self) -> list[dict]:
        return await self._db.load_experience_vectors()

    async def find_unprocessed_step_sessions(self, idle_before_ts: int) -> list[str]:
        return await self._db.find_unprocessed_step_sessions(idle_before_ts)

    async def mark_steps_processed(self, session_id: str) -> None:
        await self._db.mark_steps_processed(session_id)

    def pending_writes(self) -> int:
        """Return current queue depth (pending session writes)."""
        return self._db.queue.qsize()

    # ------------------------------------------------------------------
    # Observe Outbox — durable observe queue for proxy/watchdog
    # ------------------------------------------------------------------

    async def _ensure_outbox(self) -> None:
        await self._db.db.execute('''
            CREATE TABLE IF NOT EXISTS observe_outbox (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT    NOT NULL,
                text       TEXT    NOT NULL,
                project_id TEXT,
                role       TEXT,
                observed_at REAL,
                created_at INTEGER NOT NULL DEFAULT (unixepoch()),
                status     TEXT    NOT NULL DEFAULT 'pending',
                retry      INTEGER NOT NULL DEFAULT 0
            )
        ''')
        for column in ("project_id TEXT", "role TEXT", "observed_at REAL"):
            try:
                await self._db.db.execute(f"ALTER TABLE observe_outbox ADD COLUMN {column}")
                await self._db.db.commit()
            except Exception as e:
                if "duplicate column" not in str(e):
                    logger.error(f"Outbox migration failed: {e}")
        await self._db.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_status "
            "ON observe_outbox(status, created_at)"
        )
        await self._db.db.commit()

    async def outbox_put(
        self, session_id: str, text: str, project_id: str | None = None,
        role: str | None = None, observed_at: float | None = None,
    ) -> int:
        text = mask_secrets(text)
        cur = await self._db.db.execute(
            "INSERT INTO observe_outbox (session_id, text, project_id, role, observed_at) "
            "VALUES (?,?,?,?,?)",
            (session_id, text, project_id, role, observed_at),
        )
        await self._db.db.commit()
        return cur.lastrowid

    async def outbox_pending(self, limit: int = 20) -> list[dict]:
        async with self._db.db.execute(
            '''SELECT id, session_id, text, retry, project_id, role,
                      coalesce(observed_at, created_at)
               FROM observe_outbox
               WHERE status = 'pending'
               ORDER BY created_at
               LIMIT ?''',
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {"id": r[0], "session_id": r[1], "text": r[2], "retry": r[3], "project_id": r[4],
             "role": r[5], "observed_at": r[6]}
            for r in rows
        ]

    async def outbox_mark(
        self,
        row_id: int,
        status: str,
        retry: int | None = None,
    ) -> None:
        if retry is not None:
            await self._db.db.execute(
                "UPDATE observe_outbox SET status=?, retry=? WHERE id=?",
                (status, retry, row_id),
            )
        else:
            await self._db.db.execute(
                "UPDATE observe_outbox SET status=? WHERE id=?",
                (status, row_id),
            )
        await self._db.db.commit()

    async def outbox_cleanup(self, older_than_days: int = 7) -> int:
        cur = await self._db.db.execute(
            '''DELETE FROM observe_outbox
               WHERE status='done' AND created_at < unixepoch() - ?''',
            (older_than_days * 86400,),
        )
        await self._db.db.commit()
        return cur.rowcount
