# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import aiosqlite

from ..core.redact import mask_secrets
from ..memory.session_index import RawObservation, embedding_model_key
from .schemas import ALL_INDICES, ALL_SCHEMAS, SESSION_WORDS, SESSION_WORDS_TRIGGERS

_LOGS_ID_DB_ = ""  # internal diagnostics id

logger = logging.getLogger("mnemostroma.storage")

# Vectors of the newest content held in memory, about 1.5 KB each; older texts stay on disk.
_CONTENT_IN_MEMORY = 20_000


def _decode_anchor_vector(blob: Any, anchor_id: str, broken: list[str]) -> Any:
    """float32 vector from a stored float16 blob; None and ``anchor_id`` noted if corrupt."""
    import numpy as np
    if blob is None:
        return None
    try:
        return np.frombuffer(blob, dtype=np.float16).astype(np.float32)
    except (ValueError, TypeError):
        broken.append(anchor_id)
        return None


def _warn_broken_embeddings(broken: list[str]) -> None:
    """One line per query, not per row."""
    if broken:
        logger.warning(
            "Corrupt embedding in %d anchor(s), loaded without a vector (first: %s)",
            len(broken), broken[0],
        )


async def migrate(db: aiosqlite.Connection, sql: str) -> None:
    """Run one schema change; "already done" is normal, anything else is logged."""
    try:
        await db.execute(sql)
        await db.commit()
    except aiosqlite.Error as e:
        if "duplicate column" not in str(e):
            logger.error(f"Schema migration failed: {e} | {sql}")


async def init_db(db_path: str | Path, config: Any | None = None) -> aiosqlite.Connection:
    """Initialize SQLite database with WAL mode and schemas.

    Applies WAL journal mode, cache and mmap sizes from config if provided,
    and executes all table schemas.
    """
    db = await aiosqlite.connect(db_path)

    # Use config values or defaults (v1.5.1 fix)
    cache_sz = -8000 # 8MB default
    mmap_sz = 134217728 # 128MB default
    
    if config and hasattr(config, 'resources'):
        cache_sz = -int(config.resources.sqlite_cache_mb * 1024)
        mmap_sz = int(config.resources.sqlite_mmap_mb * 1024 * 1024)

    # Required PRAGMAs per spec (architecture_overview.md § 7)
    # Consume results to avoid aiosqlite pending cursor leak
    async with db.execute("PRAGMA journal_mode=WAL") as cur:
        await cur.fetchall()
    async with db.execute("PRAGMA synchronous=NORMAL") as cur:
        await cur.fetchall()
    async with db.execute(f"PRAGMA cache_size={cache_sz}") as cur:
        await cur.fetchall()
    async with db.execute(f"PRAGMA mmap_size={mmap_sz}") as cur:
        await cur.fetchall()

    # Apply all table schemas
    for schema in ALL_SCHEMAS:
        await db.execute(schema)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS db_snapshots (
            ts        INTEGER NOT NULL,
            db_size_mb  REAL NOT NULL DEFAULT 0.0,
            logs_size_mb REAL NOT NULL DEFAULT 0.0
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON db_snapshots(ts)"
    )

    # raw_observations table (observe_raw decoupling, v2.4+)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS raw_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT DEFAULT '',
            text TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)

    # Migrations
    await check_anchor_schema(db)
    await check_session_schema(db)
    # Before 2.6.15 any two similar conversations were called a contradiction; without a
    # decision there is none, and the flag keeps a session in RAM for good.
    await migrate(
        db, "UPDATE sessions SET conflict = 0 "
        "WHERE conflict = 1 AND coalesce(tags, '') NOT LIKE '%decision:%'"
    )
    for index in ALL_INDICES:
        await migrate(db, index)
    await _init_session_words(db)

    # Gateway R1: outbox/audit schema — always created, independent of
    # gateway.enabled (ADR-006). Deferred import avoids circular dependency
    # between storage and gateway packages.
    from mnemostroma.gateway.outbox import ensure_gateway_schema
    await ensure_gateway_schema(db)

    await db.commit()
    logger.info(f"Database initialized at {db_path}")
    return db


async def _init_session_words(db: aiosqlite.Connection) -> None:
    """Create the word index and add the sessions it does not know yet."""
    try:
        for sql in SESSION_WORDS:
            await db.execute(sql)
    except aiosqlite.OperationalError as e:
        # An SQLite build without FTS5: triggers left by another build would break every write.
        logger.warning("word search is off: %s", e)
        for name in SESSION_WORDS_TRIGGERS:
            await db.execute(f"DROP TRIGGER IF EXISTS {name}")


async def check_anchor_schema(db: aiosqlite.Connection) -> None:
    """Add missing columns to anchors table (migrations)."""
    # t_rel — added in v1.6
    await migrate(
        db, "ALTER TABLE anchors ADD COLUMN "
        "t_rel TEXT NOT NULL DEFAULT '{\"after\":[],\"before\":[],\"caused_by\":[],\"during\":[]}'"
    )
    # embedding — added in Phase 11 (Guardian/Surfacing semantic match)
    await migrate(db, "ALTER TABLE anchors ADD COLUMN embedding BLOB")
    # idx_anchors_flags_outcome — added in Phase 2 (Dreamer disk scan)
    await migrate(
        db, "CREATE INDEX IF NOT EXISTS idx_anchors_flags_outcome "
        "ON anchors(json_extract(flags, '$.outcome'))"
    )


async def check_session_schema(db: aiosqlite.Connection) -> None:
    """Add missing columns to sessions table (migrations)."""
    for sql in (
        "ALTER TABLE sessions ADD COLUMN resolution REAL DEFAULT 1.0",   # v1.7.1
        "ALTER TABLE sessions ADD COLUMN intensity REAL DEFAULT 0.0",    # v1.7.1
        "ALTER TABLE sessions ADD COLUMN session_type TEXT",             # v1.11.0
        "CREATE INDEX IF NOT EXISTS idx_sessions_type ON sessions(session_type)",
        "ALTER TABLE sessions ADD COLUMN event_role TEXT",               # v2.4
        "ALTER TABLE sessions ADD COLUMN project_id TEXT",               # v2.6
        "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id)",
    ):
        await migrate(db, sql)


# What _row_to_brief() expects, in this order.
_BRIEF_COLUMNS = (
    "session_id, created_at, importance, tags, brief, conflict, urgency, deadline_ts, "
    "urgency_expired, bare_entity, implicit_score, resolution, intensity, embedding, "
    "project_id, use_count, deep_use_count, last_use_ts, embedding_model_version"
)


class DatabaseManager:
    """Manager for async persistence to SQLite.

    Uses an internal asyncio.Queue to batch writes and avoid blocking
    the main Observer pipeline. Implements the async flush worker pattern
    defined in architecture_overview.md § 7.

    Args:
        db: Active aiosqlite connection.
        config: Full system Config (not config.storage, full Config).
        ctx: SystemContext passed for log_event instrumentation.
    """

    def __init__(self, db: aiosqlite.Connection, config: Any, ctx: Any | None = None):
        self.db = db
        self.config = config.storage
        self._embedding_model_key = embedding_model_key(config)
        self.ctx = ctx  # SystemContext — wired after bootstrap
        self.queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._running: bool = False
        # Items taken off the queue but not committed yet, shared by _worker and flush().
        self._batch: list[Any] = []
        self._write_lock = asyncio.Lock()
        self._expected_dim: int | None = None  # set by check_embedding_dim()

    async def start(self) -> None:
        """Start the async flush worker."""
        if self._worker_task is None:
            self._running = True
            self._worker_task = asyncio.create_task(self._worker())
            logger.info("DatabaseManager worker started")

    async def flush(self) -> None:
        """Drain the pending write queue to SQLite immediately.

        On return everything queued before the call is committed, including items
        the worker had already taken; if the commit fails, the error is raised.
        Stops at the stop sentinel (None) and returns it to the queue intact.
        Called by Dissolver before eviction and by the SIGUSR1 handler.
        """
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if item is None:          # stop sentinel — return it so stop() works
                self.queue.task_done()
                self.queue.put_nowait(None)
                break
            self._batch.append(item)
        await self._flush_pending()

    async def _flush_pending(self) -> None:
        """Commit self._batch; task_done() only after the commit, so join() is truthful.

        The lock makes a caller wait for a batch another task is writing right now.
        """
        async with self._write_lock:
            batch, self._batch = self._batch, []
            if not batch:
                return
            try:
                await self._flush_batch(batch)
            except BaseException:
                self._batch = batch + self._batch  # keep for the next attempt
                raise
            for _ in batch:
                self.queue.task_done()

    async def stop(self) -> None:
        """Gracefully stop the worker and flush remaining data."""
        self._running = False
        if self._worker_task:
            await self.queue.put(None)  # Sentinel
            await self._worker_task
            self._worker_task = None
            logger.info("DatabaseManager worker stopped")

    def queue_write(self, session: Any) -> None:
        """Add a SessionBrief to the persistence queue — sync, never blocks.

        On QueueFull: logs ERROR (not warning — this is an invariant violation:
        session is in RAM but will not reach disk) and increments
        ctx.metrics["dropped_sessions"] for monitoring.
        """
        try:
            self.queue.put_nowait(session)
        except asyncio.QueueFull:
            sid = getattr(session, 'session_id', '?')
            logger.error(
                "StorePipe queue full — session NOT persisted (RAM⊆DISK violated): %s", sid
            )
            if self.ctx:
                self.ctx.metrics["dropped_sessions"] = (
                    self.ctx.metrics.get("dropped_sessions", 0) + 1
                )

    async def check_embedding_dim(self, expected_dim: int) -> None:
        """Detect session vectors of another dimension (e.g. 768 after a move to 384).

        Nothing is deleted: the texts are the user's memory and vectors can be
        recomputed from them. Stale vectors are ignored on load (_decode_embedding)
        and stay on disk until the session is embedded again.
        """
        self._expected_dim = expected_dim
        try:
            async with self.db.execute(
                "SELECT COUNT(*) FROM sessions "
                "WHERE embedding IS NOT NULL AND length(embedding) != ?",
                (expected_dim * 2,),  # float16 = 2 bytes per dimension
            ) as cursor:
                stale = (await cursor.fetchone())[0]
            if stale:
                logger.error(
                    "reembed_required | expected_dim=%d stale_sessions=%d "
                    "-> kept on disk, excluded from semantic search; stop the daemon and run: "
                    "python -m mnemostroma.tools.reembed",
                    expected_dim, stale,
                )
        except aiosqlite.Error as e:
            logger.error(f"dim_migration check failed (SQLite): {e}")

    def _decode_embedding(self, blob: bytes | None) -> Any | None:
        """float16 vector from its BLOB, or None if absent or of a stale dimension."""
        import numpy as np

        if not blob:
            return None
        if self._expected_dim is not None and len(blob) != self._expected_dim * 2:
            return None
        return np.frombuffer(blob, dtype=np.float16)

    def _row_to_brief(self, row: Any) -> Any:
        """SessionBrief from a row of _BRIEF_COLUMNS."""
        from ..memory.session_index import SessionBrief

        return SessionBrief(
            session_id=row[0],
            created_at=row[1],
            importance=row[2],
            tags=json.loads(row[3]) if row[3] else [],
            brief=row[4],
            score=0.0,  # dynamic
            conflict_flag=bool(row[5]),
            urgency=row[6],
            deadline_ts=row[7],
            urgency_expired=bool(row[8]),
            bare_entity=bool(row[9]),
            implicit_score=0.5 if row[10] is None else row[10],
            resolution=1.0 if row[11] is None else row[11],
            intensity=0.0 if row[12] is None else row[12],
            embedding=self._decode_embedding(row[13]),
            project_id=row[14],
            use_count=row[15] or 0,
            deep_use_count=row[16] or 0,
            last_use_ts=row[17],
            embedding_model_version=row[18] or self._embedding_model_key,
        )

    async def check_embedding_model(self, model_key: str | None = None) -> bool:
        """Detect vectors made by an embedder other than the active one.

        check_embedding_dim() cannot catch a same-dimension model swap
        (e5-small 384d -> granite-r2 384d): the vectors stay readable but are no
        longer comparable, and the search silently returns noise.

        Nothing is deleted: a session without its full text still has a brief, and
        content versions keep content_raw. Returns True while re-embedding is
        pending; mnemostroma.tools.reembed does it and registers the new model.
        """
        key = model_key or self._embedding_model_key
        try:
            async with self.db.execute(
                "SELECT model_key FROM embedding_model_registry WHERE is_current = 1 LIMIT 1"
            ) as cursor:
                row = await cursor.fetchone()
            registered = row[0] if row else None

            if registered is None:
                # First run under this mechanism — infer from the rows themselves.
                async with self.db.execute(
                    "SELECT embedding_model_version FROM sessions "
                    "WHERE embedding IS NOT NULL LIMIT 1"
                ) as cursor:
                    row = await cursor.fetchone()
                registered = row[0] if row and row[0] else None

            if registered is None or registered == key:
                await self._register_embedding_model(key)
                return False

            logger.error(
                "reembed_required | registered=%s active=%s "
                "-> index is stale, stop the daemon and run: python -m mnemostroma.tools.reembed",
                registered, key,
            )
            if self.ctx is not None:
                self.ctx.metrics["embedding_migration_pending"] = True
            return True

        except aiosqlite.Error as e:
            logger.error(f"embedding model check failed (SQLite): {e}")
        except Exception as e:
            logger.error(f"embedding model check failed: {e}")
        return False

    async def _register_embedding_model(self, key: str) -> None:
        """Mark `key` as the current embedder in embedding_model_registry."""
        import time
        try:
            await self.db.execute("UPDATE embedding_model_registry SET is_current = 0")
            await self.db.execute(
                "INSERT INTO embedding_model_registry "
                "(model_key, model_name, dim, quantization, registered_at, is_current) "
                "VALUES (?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(model_key) DO UPDATE SET registered_at = excluded.registered_at, "
                "is_current = 1",
                (key, key, getattr(self.config, "embedding_dim", None), "int8", int(time.time())),
            )
            await self.db.commit()
        except aiosqlite.Error as e:
            logger.error(f"embedding model registry update failed: {e}")

    async def get_all_embeddings(self, expected_dim: int = 768) -> list[tuple[str, Any]]:
        """Retrieve all session embeddings from SQLite for HNSW hydration.
        
        Args:
            expected_dim: Expected dimension of the embedding vector.
            
        Returns:
            List of (session_id, numpy_vector) tuples.
        """
        results = []
        stale = 0
        try:
            import numpy as np
            async with self.db.execute(
                "SELECT session_id, embedding FROM sessions WHERE embedding IS NOT NULL"
            ) as cursor:
                async for row in cursor:
                    session_id, raw_bytes = row
                    try:
                        vec = np.frombuffer(raw_bytes, dtype=np.float16)
                        if vec.shape[0] != expected_dim:
                            stale += 1
                            continue
                        results.append((session_id, vec))
                    except Exception as e:
                        logger.error(f"Failed to deserialize embedding for {session_id}: {e}")
        except Exception as e:
            logger.error(f"Error fetching embeddings for hydration: {e}")
        if stale:
            logger.warning(f"{stale} session vectors skipped: dimension != {expected_dim}")
        
        return results

    async def get_all_session_briefs(self, limit: int | None = None, principles: int = 40) -> list[Any]:
        """Retrieve session metadata for ram_index hydration.

        Args:
            limit: Max sessions to load (hydration cap). None = all (legacy).
                   What must always be in RAM comes first (newest principles, live deadline:
                   dissolver_specification_v1.3 §6), then importance and created_at,
                   which approximate Score at bootstrap (§11).
            principles: How many of the newest principles come first; the others count as important.

        Returns:
            List of SessionBrief objects.
        """
        results = []
        try:

            sql = f"""SELECT {_BRIEF_COLUMNS} FROM sessions
                      ORDER BY
                        CASE
                          WHEN session_id IN (SELECT session_id FROM sessions WHERE importance = 'principle'
                                              ORDER BY created_at DESC LIMIT ?) THEN 5
                          WHEN deadline_ts > CAST(strftime('%s', 'now') AS INTEGER)
                               AND NOT COALESCE(urgency_expired, 0) THEN 4
                          WHEN importance = 'critical'  THEN 3
                          WHEN importance IN ('important', 'principle') THEN 2
                          ELSE 1
                        END DESC,
                        created_at DESC"""
            params: list = [principles]
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)

            async with self.db.execute(sql, params) as cursor:
                async for row in cursor:
                    # Guard: created_at must never be None or zero
                    if not row[1]:
                        logger.error(
                            "Hydration invariant: session %s has created_at=%s", row[0], row[1],
                        )
                        continue
                    results.append(self._row_to_brief(row))
        except Exception as e:
            logger.error(f"Error fetching session briefs for hydration: {e}")
            
        return results

    async def get_session_by_id(self, session_id: str) -> Any | None:
        """Load a single session from SQLite by session_id (cold load for ctx.load()).

        Returns SessionBrief or None if not found.
        """
        try:
            async with self.db.execute(
                f"SELECT {_BRIEF_COLUMNS} FROM sessions WHERE session_id = ?",
                (session_id,)
            ) as cursor:
                row = await cursor.fetchone()
                return self._row_to_brief(row) if row else None
        except Exception as e:
            logger.error(f"get_session_by_id({session_id}): {e}")
            return None

    # Alias for SessionPort compatibility
    load_session = get_session_by_id

    async def delete_session(self, session_id: str) -> None:
        """Permanently delete a session and its associated content/precision logs."""
        try:
            await self.db.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            await self.db.execute("DELETE FROM content_blocks WHERE session_id = ?", (session_id,))
            await self.db.execute("DELETE FROM precision_log WHERE session_id = ?", (session_id,))
            # Orphan chunk vectors would hydrate into the index on the next start and
            # answer searches for a session that no longer exists.
            await self.db.execute(
                "DELETE FROM session_chunk_vectors WHERE session_id = ?", (session_id,)
            )
            await self.db.execute(
                "DELETE FROM session_summaries WHERE session_id = ?", (session_id,)
            )
            await self.db.commit()
            logger.info(f"Session {session_id} deleted from SQLite")
        except Exception as e:
            logger.error(f"Failed to delete session {session_id}: {e}")
            raise

    async def update_session_score(self, session_id: str, score: float) -> None:
        """Update the implicit_score for a session."""
        try:
            await self.db.execute(
                "UPDATE sessions SET implicit_score = ?, updated_at = ? WHERE session_id = ?",
                (score, int(time.time()), session_id)
            )
            await self.db.commit()
        except Exception as e:
            logger.error(f"Failed to update score for session {session_id}: {e}")
            raise

    async def list_sessions_by_score(self, limit: int = 50) -> list:
        """List sessions ordered by implicit_score DESC."""

        results = []
        try:
            async with self.db.execute(
                f"SELECT {_BRIEF_COLUMNS} FROM sessions ORDER BY implicit_score DESC LIMIT ?",
                (limit,)
            ) as cursor:
                async for row in cursor:
                    brief = self._row_to_brief(row)
                    brief.score = brief.implicit_score
                    results.append(brief)
        except Exception as e:
            logger.error(f"list_sessions_by_score failed: {e}")
        return results

    async def list_sessions_by_tags(
        self, tags: list[str], limit: int = 50, importance: str | None = None
    ) -> list:
        """Sessions that have every one of ``tags``, newest first."""
        where = ["EXISTS (SELECT 1 FROM json_each(sessions.tags) WHERE value = ?)"] * len(tags)
        params: list[Any] = list(tags)
        if importance is not None:
            where.append("importance = ?")
            params.append(importance)
        async with self.db.execute(
            f"SELECT {_BRIEF_COLUMNS} FROM sessions WHERE {' AND '.join(where) or '1'} "
            "ORDER BY created_at DESC LIMIT ?",
            (*params, limit),
        ) as cursor:
            return [self._row_to_brief(row) async for row in cursor]

    async def session_ids_between(self, window: tuple[float, float]) -> set[str]:
        """Ids of the sessions made in [start, end)."""
        rows = await self.db.execute_fetchall(
            "SELECT session_id FROM sessions WHERE created_at >= ? AND created_at < ?", window)
        return {row[0] for row in rows}

    async def search_session_words(
        self, match: str, limit: int, window: tuple[float, float] | None = None,
    ) -> list[tuple[str, float, str]]:
        """Sessions for an FTS5 expression, best first: (session_id, score > 0, text)."""
        inside = ("AND session_id IN (SELECT session_id FROM sessions WHERE created_at >= ? AND created_at < ?) "
                  if window else "")
        try:
            return [tuple(row) for row in await self.db.execute_fetchall(
                "SELECT session_id, -bm25(session_words), body FROM session_words "
                f"WHERE session_words MATCH ? {inside}ORDER BY bm25(session_words) LIMIT ?",
                (match, *(window or ()), limit),
            )]
        except aiosqlite.OperationalError as e:
            logger.warning("word search failed: %s", e)
            return []

    async def count_sessions_with_words(self, stems: list[str], limit: int = 2000) -> dict[str, int]:
        """Sessions that contain each word, counted up to ``limit``: more is "common"."""
        counts = {}
        for stem in stems:
            rows = await self.db.execute_fetchall(
                "SELECT count(*) FROM (SELECT 1 FROM session_words WHERE session_words MATCH ? LIMIT ?)",
                (f'"{stem}"*' if len(stem) > 3 else f'"{stem}"', limit),
            )
            counts[stem] = next(iter(rows))[0]
        return counts

    async def load_decisions(self, max_chars: int) -> tuple[int, list[tuple]]:
        """(number of sessions, rows of session_id, type, brief, project_id, created_at, start of the text).

        Only anchors with a session: ctx_full has nothing to show for the others.
        """
        total = await self.db.execute_fetchall("SELECT count(*) FROM sessions")
        rows = await self.db.execute_fetchall(
            "SELECT s.session_id, a.anchor_type, coalesce(s.brief, ''), s.project_id, s.created_at, "
            "substr(coalesce(s.content_full, ''), 1, ?) FROM anchors a JOIN sessions s ON s.session_id = a.anchor_id "
            "WHERE a.anchor_type IN ('decision', 'constraint', 'principle')",
            (max_chars,),
        )
        return next(iter(total))[0], [tuple(r) for r in rows]

    async def get_session_texts(self, session_ids: list[str], max_chars: int) -> dict[str, str]:
        """First ``max_chars`` of content_full by session id; sessions without text are left out."""
        marks = ",".join("?" * len(session_ids))
        rows = await self.db.execute_fetchall(
            f"SELECT session_id, substr(content_full, 1, ?) FROM sessions "
            f"WHERE session_id IN ({marks}) AND content_full != ''",
            (max_chars, *session_ids),
        )
        return dict(rows)

    async def get_sessions_by_ids(self, session_ids: list[str]) -> list:
        """SessionBriefs for the given ids; missing ones are left out."""
        marks = ",".join("?" * len(session_ids))
        async with self.db.execute(
            f"SELECT {_BRIEF_COLUMNS} FROM sessions WHERE session_id IN ({marks})", session_ids
        ) as cursor:
            return [self._row_to_brief(row) async for row in cursor]

    async def get_all_content_embeddings(self, expected_dim: int = 768) -> list[tuple[str, int, Any]]:
        """Retrieve all content embeddings for HNSW content hydration.

        WHY: Necessary for cold bootstrap which restores the content layer focus.
        Returns:
            List of (content_id, version, numpy_vector) tuples.
        """
        results = []
        try:
            import numpy as np
            async with self.db.execute(
                "SELECT content_id, version, embedding FROM content_versions WHERE embedding IS NOT NULL "
                "ORDER BY created_at DESC LIMIT ?", (_CONTENT_IN_MEMORY,),
            ) as cursor:
                async for row in cursor:
                    content_id, version, raw_bytes = row
                    try:
                        vec = np.frombuffer(raw_bytes, dtype=np.float16)
                        if vec.shape[0] != expected_dim:
                            logger.warning(f"Content dim mismatch {content_id}_v{version}: expected {expected_dim}, got {vec.shape[0]}")
                            continue
                        results.append((content_id, version, vec))
                    except Exception as e:
                        logger.error(f"Failed to deserialize content embedding {content_id}_v{version}: {e}")
        except Exception as e:
            logger.error(f"Error fetching content embeddings: {e}")
        return results

    async def save_anchor(self, anchor: Any) -> None:
        """Persist anchor to SQLite."""
        data = anchor.to_dict()
        import numpy as np
        emb_bytes = None
        if anchor.embedding is not None:
            emb_bytes = anchor.embedding.astype(np.float16).tobytes()
        try:
            await self.db.execute(
                """INSERT OR REPLACE INTO anchors
                   (anchor_id, session_id, anchor_type, brief, key_facts, flags,
                    decay_level, access_count, last_accessed_at, t_rel, created_at, updated_at,
                    embedding)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    data["anchor_id"],
                    data["session_id"],
                    data["anchor_type"],
                    data["brief"],
                    json.dumps(data["key_facts"], ensure_ascii=False),
                    json.dumps(data["flags"], ensure_ascii=False),
                    data["decay_level"],
                    data["access_count"],
                    data["last_accessed_at"],
                    json.dumps(data.get("t_rel", {"after": [], "before": [], "caused_by": [], "during": []}), ensure_ascii=False),
                    data["created_at"],
                    data["updated_at"],
                    emb_bytes,
                )
            )
            await self.db.commit()
        except Exception as e:
            logger.error(f"Failed to save anchor {anchor.anchor_id}: {e}")

    async def load_anchors(self, limit: int = 1000) -> list:
        """Load most recently accessed anchors for RAM index hydration."""
        anchors = []
        broken: list[str] = []
        try:
            async with self.db.execute(
                """SELECT anchor_id, session_id, anchor_type, brief, key_facts, flags,
                          decay_level, access_count, last_accessed_at, t_rel, created_at, updated_at,
                          embedding
                   FROM anchors
                   ORDER BY last_accessed_at DESC
                   LIMIT ?""",
                (limit,)
            ) as cursor:
                async for row in cursor:
                    from ..subconscious.anchor import Anchor
                    emb = _decode_anchor_vector(row[12], row[0], broken)
                    anchors.append(Anchor(
                        anchor_id=row[0],
                        session_id=row[1],
                        anchor_type=row[2],
                        brief=row[3],
                        key_facts=json.loads(row[4]),
                        flags=json.loads(row[5]),
                        decay_level=row[6],
                        access_count=row[7],
                        last_accessed_at=row[8],
                        t_rel=json.loads(row[9]),
                        created_at=row[10],
                        updated_at=row[11],
                        embedding=emb,
                    ))
        except Exception as e:
            logger.error(f"Error loading anchors: {e}")
        _warn_broken_embeddings(broken)
        return anchors

    async def get_anchor(self, anchor_id: str) -> Any | None:
        """Load single anchor from SQLite (for resurface from silt)."""
        try:
            async with self.db.execute(
                """SELECT anchor_id, session_id, anchor_type, brief, key_facts, flags,
                          decay_level, access_count, last_accessed_at, t_rel, created_at, updated_at,
                          embedding
                   FROM anchors WHERE anchor_id = ?""",
                (anchor_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return None

                broken: list[str] = []
                emb = _decode_anchor_vector(row[12], row[0], broken)
                _warn_broken_embeddings(broken)

                from ..subconscious.anchor import Anchor
                return Anchor(
                    anchor_id=row[0],
                    session_id=row[1],
                    anchor_type=row[2],
                    brief=row[3],
                    key_facts=json.loads(row[4]),
                    flags=json.loads(row[5]),
                    decay_level=row[6],
                    access_count=row[7],
                    last_accessed_at=row[8],
                    t_rel=json.loads(row[9]),
                    created_at=row[10],
                    updated_at=row[11],
                    embedding=emb,
                )
        except Exception as e:
            logger.error(f"Error getting anchor {anchor_id}: {e}")
            return None

    async def find_anchors_by_flags(
        self,
        outcome: str | None = None,
        multi_session: bool | None = None,
        anchor_type: str | None = None,
        session_id: str | None = None,
        decay_level_max: int = 3,
        limit: int = 50,
        offset: int = 0,
    ) -> list:
        """Query anchors from disk by flag patterns using json_extract.

        Uses idx_anchors_flags_outcome expression index when outcome filter is set.

        Args:
            outcome: Filter by flags.outcome ('pending','success','failure','neutral',
                     'abandoned'). None = no filter.
            multi_session: Filter by flags.multi_session. None = no filter.
                           NOTE (T1): bool is converted to int (1/0) — SQLite json_extract
                           returns integers for JSON booleans, not Python bools.
            anchor_type: Filter by anchor_type column. None = no filter.
            session_id: Filter by session_id column. None = no filter.
            decay_level_max: Inclusive upper bound on decay_level (0–3).
            limit: Page size for iterative deepening.
            offset: Pagination offset for iterative deepening.

        Returns:
            List of Anchor objects, ordered by last_accessed_at DESC.
        """

        from ..subconscious.anchor import Anchor

        conditions = ["decay_level <= ?"]
        params: list = [decay_level_max]

        if outcome is not None:
            conditions.append("json_extract(flags, '$.outcome') = ?")
            params.append(outcome)

        if multi_session is not None:
            # T1 fix: json_extract returns 1/0 for JSON true/false
            conditions.append("json_extract(flags, '$.multi_session') = ?")
            params.append(1 if multi_session else 0)

        if anchor_type is not None:
            conditions.append("anchor_type = ?")
            params.append(anchor_type)

        if session_id is not None:
            conditions.append("session_id = ?")
            params.append(session_id)

        where = " AND ".join(conditions)
        params.extend([limit, offset])

        sql = (
            f"SELECT anchor_id, session_id, anchor_type, brief, key_facts, flags, "
            f"decay_level, access_count, last_accessed_at, t_rel, created_at, updated_at, "
            f"embedding "
            f"FROM anchors "
            f"WHERE {where} "
            f"ORDER BY last_accessed_at DESC "
            f"LIMIT ? OFFSET ?"
        )

        results = []
        broken: list[str] = []
        try:
            async with self.db.execute(sql, params) as cursor:
                async for row in cursor:
                    emb = _decode_anchor_vector(row[12], row[0], broken)
                    results.append(Anchor(
                        anchor_id=row[0],
                        session_id=row[1],
                        anchor_type=row[2],
                        brief=row[3],
                        key_facts=json.loads(row[4]),
                        flags=json.loads(row[5]),
                        decay_level=row[6],
                        access_count=row[7],
                        last_accessed_at=row[8],
                        t_rel=json.loads(row[9]),
                        created_at=row[10],
                        updated_at=row[11],
                        embedding=emb,
                    ))
        except Exception as e:
            logger.error("find_anchors_by_flags failed: %s", e)
        _warn_broken_embeddings(broken)
        return results

    async def find_sessions_by_flags(
        self,
        importance: str | None = None,
        urgency: str | None = None,
        has_tag: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list:
        """Query SessionBriefs from disk by field/tag patterns.

        Uses indexed columns (importance, urgency) directly.
        For has_tag: uses json_each() on SQLite 3.38.0+, falls back to LIKE
        on older versions (T2 fix). Fallback warning logged once per process.

        Args:
            importance: Filter by importance column. None = no filter.
            urgency: Filter by urgency column. None = no filter.
            has_tag: Tags JSON array must contain this string. None = no filter.
            limit: Page size.
            offset: Pagination offset.

        Returns:
            List of SessionBrief objects ordered by created_at DESC.
        """
        import sqlite3



        conditions = []
        params: list = []

        if importance is not None:
            conditions.append("s.importance = ?")
            params.append(importance)

        if urgency is not None:
            conditions.append("s.urgency = ?")
            params.append(urgency)

        if has_tag is not None:
            # T2: json_each() available only in SQLite 3.38.0+
            sqlite_ver = tuple(int(x) for x in sqlite3.sqlite_version.split("."))
            if sqlite_ver >= (3, 38, 0):
                conditions.append(
                    "EXISTS (SELECT 1 FROM json_each(s.tags) WHERE value = ?)"
                )
                params.append(has_tag)
            else:
                if not getattr(self, "_json_each_warned", False):
                    logger.warning(
                        "find_sessions_by_flags: SQLite %s < 3.38.0, "
                        "json_each() unavailable — using LIKE fallback for tag search",
                        sqlite3.sqlite_version,
                    )
                    self._json_each_warned = True
                conditions.append('s.tags LIKE ?')
                params.append(f'%"{has_tag}"%')

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.extend([limit, offset])

        sql = (
            f"SELECT {_BRIEF_COLUMNS} "
            f"FROM sessions s "
            f"{where} "
            f"ORDER BY s.created_at DESC "
            f"LIMIT ? OFFSET ?"
        )

        results = []
        try:
            async with self.db.execute(sql, params) as cursor:
                async for row in cursor:
                    results.append(self._row_to_brief(row))
        except Exception as e:
            logger.error("find_sessions_by_flags failed: %s", e)
        return results

    async def get_full_session(self, session_id: str) -> dict | None:
        """Load full session record from SQLite including content_full.
        
        Returns dict matching tool expectations or None.
        """
        try:
            async with self.db.execute(
                """SELECT session_id, brief, why_log, content_full, tags,
                          importance, created_at, conflict
                   FROM sessions WHERE session_id = ?""",
                (session_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return None
                
                try:
                    tags_val = json.loads(row[4]) if row[4] else []
                except Exception:
                    tags_val = []

                return {
                    "session_id": row[0],
                    "brief": row[1],
                    "why_log": row[2],
                    "content_full": row[3],
                    "tags": tags_val,
                    "importance": row[5],
                    "created_at": row[6],
                    "conflict": bool(row[7]),
                }
        except Exception as e:
            logger.error(f"get_full_session: db error for {session_id}: {e}")
            return None

    async def list_recent_sessions(
        self, cutoff_ts: float, sql_field: str, limit: int, until_ts: float | None = None,
    ) -> list[dict]:
        """List sessions observed or accessed within the last N days."""
        results: list[dict] = []
        try:
            async with self.db.execute(
                f"""SELECT session_id, brief, importance, created_at,
                           last_use_ts, tags, resolution
                    FROM sessions
                    WHERE {sql_field} >= ? AND {sql_field} < ?
                    ORDER BY {sql_field} DESC
                    LIMIT ?""",
                (cutoff_ts, 1e18 if until_ts is None else until_ts, limit)
            ) as cursor:
                rows = await cursor.fetchall()
            
            now = time.time()
            for row in rows:
                try:
                    tags = json.loads(row[5]) if row[5] else []
                except Exception:
                    tags = []
                age_days = (now - row[3]) / 86400
                results.append({
                    "session_id": row[0],
                    "brief": row[1],
                    "importance": row[2],
                    "created_at": row[3],
                    "last_accessed_at": row[4] or row[3],
                    "age_days": round(age_days, 2),
                    "resolution": row[6] if row[6] is not None else 1.0,
                    "tags": tags,
                })
        except Exception as e:
            logger.error(f"list_recent_sessions: SQLite error: {e}")
            
        return results

    async def list_precision_entries(
        self,
        precision_type: str | None = None,
        importance: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Read precision artifacts from SQLite precision_log table."""
        conditions = []
        params: list[Any] = []
        if precision_type:
            conditions.append("type = ?")
            params.append(precision_type)
        if importance:
            conditions.append("importance = ?")
            params.append(importance)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)

        try:
            async with self.db.execute(
                f"""SELECT precision_id, session_id, type, value, context_tag, importance, created_at
                    FROM precision_log {where} ORDER BY created_at DESC LIMIT ?""",
                params
            ) as cursor:
                rows = await cursor.fetchall()
        except Exception as e:
            logger.error(f"list_precision_entries: db error: {e}")
            return []

        return [
            {
                "precision_id": r[0],
                "session_id": r[1],
                "type": r[2],
                "value": r[3],
                "context_tag": r[4],
                "importance": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]

    async def search_sessions_by_time(self, lo: int, hi: int, limit: int) -> list[dict]:
        """Find sessions WHERE created_at >= lo AND created_at < hi. Uses idx_sessions_date."""
        results: list[dict] = []
        try:
            async with self.db.execute(
                """SELECT session_id, brief, importance, created_at, tags
                   FROM sessions
                   WHERE created_at >= ? AND created_at < ?
                   ORDER BY created_at ASC
                   LIMIT ?""",
                (lo, hi, limit)
            ) as cursor:
                async for row in cursor:
                    try:
                        tags = json.loads(row[4]) if row[4] else []
                    except Exception:
                        tags = []
                    results.append({
                        "session_id": row[0],
                        "brief": row[1],
                        "importance": row[2],
                        "created_at": row[3],
                        "tags": tags,
                    })
        except Exception as e:
            logger.error(f"search_sessions_by_time({lo}, {hi}, {limit}): {e}")
        return results

    async def check_experience_schema(self) -> None:
        """Add emotion columns to experience_metrics if they don't exist (v1.4 migration)."""
        new_columns = [
            ("emotion_positive",      "INTEGER NOT NULL DEFAULT 0"),
            ("emotion_negative",      "INTEGER NOT NULL DEFAULT 0"),
            ("emotion_intensity_sum", "REAL    NOT NULL DEFAULT 0.0"),
        ]
        try:
            async with self.db.execute("PRAGMA table_info(experience_metrics)") as cursor:
                existing = {row[1] async for row in cursor}
            for col_name, col_def in new_columns:
                if col_name not in existing:
                    await self.db.execute(
                        f"ALTER TABLE experience_metrics ADD COLUMN {col_name} {col_def}"
                    )
                    logger.info(f"experience_schema: added column {col_name}")
            await self.db.commit()
        except Exception as e:
            logger.error(f"check_experience_schema failed: {e}")

    async def upsert_experience(self, tag: str, session_count: int, score_sum: float,
                                conflict_count: int, last_updated: int,
                                emotion_positive: int = 0, emotion_negative: int = 0,
                                emotion_intensity_sum: float = 0.0) -> None:
        """Upsert a single experience cluster row."""
        try:
            await self.db.execute(
                """INSERT INTO experience_metrics
                       (tag, session_count, score_sum, conflict_count, last_updated,
                        emotion_positive, emotion_negative, emotion_intensity_sum)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(tag) DO UPDATE SET
                       session_count=excluded.session_count,
                       score_sum=excluded.score_sum,
                       conflict_count=excluded.conflict_count,
                       last_updated=excluded.last_updated,
                       emotion_positive=excluded.emotion_positive,
                       emotion_negative=excluded.emotion_negative,
                       emotion_intensity_sum=excluded.emotion_intensity_sum""",
                (tag, session_count, round(score_sum, 4), conflict_count, last_updated,
                 emotion_positive, emotion_negative, round(emotion_intensity_sum, 4))
            )
            await self.db.commit()
        except Exception as e:
            logger.error(f"Failed to upsert experience for tag '{tag}': {e}")

    async def load_experience(self) -> list[dict]:
        """Load all experience clusters for RAM hydration on bootstrap."""
        rows = []
        try:
            async with self.db.execute(
                """SELECT tag, session_count, score_sum, conflict_count, last_updated,
                          emotion_positive, emotion_negative, emotion_intensity_sum
                   FROM experience_metrics"""
            ) as cursor:
                async for row in cursor:
                    rows.append({
                        "tag": row[0],
                        "session_count": row[1],
                        "score_sum": row[2],
                        "conflict_count": row[3],
                        "last_updated": row[4],
                        "emotion_positive": row[5] if row[5] is not None else 0,
                        "emotion_negative": row[6] if row[6] is not None else 0,
                        "emotion_intensity_sum": row[7] if row[7] is not None else 0.0,
                    })
        except Exception as e:
            logger.error(f"Failed to load experience metrics: {e}")
        return rows

    async def _worker(self) -> None:
        """Background worker that flushes batched sessions to SQLite."""
        last_flush = time.time()

        while True:
            try:
                try:
                    # Wait for items OR timeout to trigger periodic flush
                    item = await asyncio.wait_for(
                        self.queue.get(),
                        timeout=self.config.async_flush_interval_sec
                    )
                except TimeoutError:
                    item = "TIMEOUT"

                if item is None:  # Shutdown sentinel MUST be checked first
                    try:
                        await self._flush_pending()
                    except Exception as e:
                        # Must not go on: the sentinel is consumed, stop() would hang.
                        logger.error(
                            f"Final flush failed, {len(self._batch)} items lost: {e}",
                            exc_info=True,
                        )
                    self.queue.task_done()
                    break

                if item != "TIMEOUT":
                    self._batch.append(item)

                now = time.time()
                should_flush = (
                    len(self._batch) >= self.config.batch_flush_size or
                    (now - last_flush) >= self.config.async_flush_interval_sec
                )
                if self._batch and should_flush:
                    last_flush = now
                    await self._flush_pending()

            except aiosqlite.Error as e:
                logger.error(f"SQLite error in worker: {e}", exc_info=True)
            except Exception as e:
                logger.error(f"Error in DatabaseManager worker: {e}", exc_info=True)

    async def _flush_batch(self, batch: list[Any]) -> None:
        """Persist a batch of objects to SQLite.

        Handles SessionBrief (session index) and dict (content branch) payloads.
        """
        import numpy as np
        now_ts = int(time.time())

        for item in batch:
            try:
                # 1. Handle SessionBrief (Session Index)
                if hasattr(item, 'session_id') and hasattr(item, 'brief'):
                    session = item
                    urgency_active = (
                        bool(getattr(session, 'deadline_ts', None)) and
                        not session.urgency_expired and
                        (session.deadline_ts or 0) > now_ts
                    )

                    await self.db.execute(
                        """
                        INSERT INTO sessions
                        (session_id, created_at, updated_at, importance, tags, brief,
                         conflict, urgency, deadline_ts, urgency_active, urgency_expired,
                         project_id,
                         bare_entity, embedding_model_version, embedding,
                         use_count, deep_use_count, last_use_ts, implicit_score,
                         resolution, intensity, content_full, event_role)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(session_id) DO UPDATE SET
                            updated_at = excluded.updated_at,
                            importance = excluded.importance,
                            tags = excluded.tags,
                            brief = excluded.brief,
                            conflict = excluded.conflict,
                            urgency = excluded.urgency,
                            deadline_ts = excluded.deadline_ts,
                            urgency_active = excluded.urgency_active,
                            urgency_expired = excluded.urgency_expired,
                            project_id = COALESCE(excluded.project_id, project_id),
                            bare_entity = excluded.bare_entity,
                            embedding_model_version = CASE WHEN excluded.embedding IS NULL
                                THEN embedding_model_version ELSE excluded.embedding_model_version END,
                            embedding = COALESCE(excluded.embedding, embedding),
                            use_count = MAX(excluded.use_count, COALESCE(use_count, 0)),
                            deep_use_count = MAX(excluded.deep_use_count, COALESCE(deep_use_count, 0)),
                            last_use_ts = COALESCE(MAX(excluded.last_use_ts, last_use_ts),
                                                   excluded.last_use_ts, last_use_ts),
                            implicit_score = excluded.implicit_score,
                            resolution = excluded.resolution,
                            intensity = excluded.intensity,
                            content_full = COALESCE(excluded.content_full, content_full),
                            event_role = COALESCE(excluded.event_role, event_role)
                        """,
                        (
                            session.session_id,
                            session.created_at,
                            now_ts,
                            session.importance,
                            json.dumps(session.tags),
                            session.brief,
                            1 if session.conflict_flag else 0,
                            session.urgency,
                            session.deadline_ts,
                            1 if urgency_active else 0,
                            1 if session.urgency_expired else 0,
                            getattr(session, "project_id", None),
                            1 if session.bare_entity else 0,
                            session.embedding_model_version,
                            session.embedding.astype(np.float16).tobytes() if session.embedding is not None else None,
                            getattr(session, 'use_count', 0),
                            getattr(session, 'deep_use_count', 0),
                            getattr(session, 'last_use_ts', None),
                            getattr(session, 'implicit_score', 0.5),
                            getattr(session, 'resolution', 1.0),
                            getattr(session, 'intensity', 0.0),
                            getattr(session, 'content_full', None),
                            getattr(session, 'event_role', None),
                        )
                    )

                    # Persist precision_items to precision_log if present
                    precision_items = getattr(session, 'precision_items', [])
                    if precision_items:
                        for p in precision_items:
                            await self.db.execute(
                                """
                                INSERT INTO precision_log
                                (precision_id, session_id, type, value, context_tag, importance, created_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(precision_id) DO UPDATE SET
                                    value = excluded.value,
                                    importance = excluded.importance,
                                    created_at = excluded.created_at
                                WHERE value IS NOT excluded.value
                                """,
                                (
                                    p.get("id", f"{session.session_id}_{p.get('type', 'item')}"),
                                    session.session_id,
                                    p.get("type"),
                                    p.get("value"),
                                    p.get("context_tag"),
                                    session.importance,
                                    session.created_at,
                                )
                            )

                # 2. Handle ContentBlock (Content Branch)
                elif isinstance(item, dict) and item.get("type") == "content_block":
                    await self.db.execute(
                        "INSERT OR REPLACE INTO content_blocks (content_id, session_id, content_type, status) VALUES (?, ?, ?, ?)",
                        (item["content_id"], item["session_id"], item["content_type"], item["status"])
                    )

                # 3. Handle ContentVersion (Content Branch)
                elif isinstance(item, dict) and item.get("type") == "content_version":
                    await self.db.execute(
                        """
                        INSERT INTO content_versions 
                        (content_id, version, content_hash, content_raw, content_diff, content_tags, why_changed, embedding, created_at, status)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["content_id"],
                            item["version"],
                            item["content_hash"],
                            item["content_raw"],
                            item["content_diff"],
                            json.dumps(item["content_tags"]),
                            item["why_changed"],
                            item["embedding"],
                            item["created_at"],
                            item.get("status", "active"),
                        )
                    )

                # 4. Handle RawObservation (MITM observer, decoupled from event loop)
                elif isinstance(item, RawObservation):
                    await self.db.execute(
                        "INSERT INTO raw_observations (session_id, role, text) VALUES (?, ?, ?)",
                        (item.session_id, item.role, item.text),
                    )

            except Exception as e:
                # One bad item must not block the others or be retried forever.
                logger.error(
                    f"Item NOT persisted ({type(item).__name__}): {type(e).__name__}: {e}",
                    exc_info=True,
                )
                if self.ctx is not None:
                    self.ctx.metrics["dropped_items"] = self.ctx.metrics.get("dropped_items", 0) + 1

        try:
            await self.db.commit()
        except aiosqlite.Error:
            await self.db.rollback()  # the caller retries the whole batch
            raise

        # Log storage flush (v1.0 spec — Point #15)
        if self.ctx is not None:
            pass

        logger.debug(f"Flushed {len(batch)} sessions to SQLite")


# Backward compatibility alias
    async def insert_session_steps(self, rows: list[dict]) -> None:
        try:
            query = """
                INSERT OR IGNORE INTO session_steps
                (session_id, msg_index, ts, importance, tags, outcome, processed)
                VALUES (?, ?, ?, ?, ?, ?, 0)
            """
            values = [
                (
                    r["session_id"],
                    r["msg_index"],
                    r["ts"],
                    r["importance"],
                    json.dumps(r.get("tags", []), ensure_ascii=False),
                    r.get("outcome")
                )
                for r in rows
            ]
            await self.db.executemany(query, values)
            await self.db.commit()
        except Exception as e:
            logger.error(f"insert_session_steps failed: {e}")

    async def load_session_steps(self, session_id: str) -> list[dict]:
        results = []
        broken_tags = 0
        try:
            async with self.db.execute(
                """SELECT session_id, msg_index, ts, importance, tags, outcome, processed
                   FROM session_steps
                   WHERE session_id = ?
                   ORDER BY msg_index""",
                (session_id,)
            ) as cursor:
                async for row in cursor:
                    tags = []
                    try:
                        if row[4]:
                            tags = json.loads(row[4])
                    except (ValueError, TypeError):
                        broken_tags += 1
                    results.append({
                        "session_id": row[0],
                        "msg_index": row[1],
                        "ts": row[2],
                        "importance": row[3],
                        "tags": tags,
                        "outcome": row[5],
                        "processed": row[6]
                    })
        except Exception as e:
            logger.error(f"load_session_steps failed: {e}")
        if broken_tags:
            logger.warning(
                "Unreadable tags in %d step(s) of session %s, loaded without tags",
                broken_tags, session_id,
            )
        return results

    async def save_chunk_vectors(
        self, session_id: str, vectors: list, dim: int, model_version: str | None = None
    ) -> None:
        """Replace the chunk vectors of one session (E-2, D2).

        Replace, not append: a re-embedded session must not leave the vectors of its
        previous text in the index, or search would answer from text that no longer
        exists.
        """
        import time

        try:
            await self.db.execute(
                "DELETE FROM session_chunk_vectors WHERE session_id = ?", (session_id,)
            )
            if vectors:
                now = int(time.time())
                version = model_version or self._embedding_model_key
                await self.db.executemany(
                    """INSERT INTO session_chunk_vectors
                       (session_id, chunk_index, vec, dim, model_version, ts)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    [
                        (session_id, i, vec.astype("float16").tobytes(), dim, version, now)
                        for i, vec in enumerate(vectors)
                    ],
                )
            await self.db.commit()
        except Exception as e:
            logger.error(f"save_chunk_vectors failed for {session_id}: {e}")

    async def get_all_chunk_vectors(self, expected_dim: int) -> list[tuple[str, int, Any]]:
        """All chunk vectors for index hydration: (session_id, chunk_index, vector)."""
        import numpy as np

        results: list[tuple[str, int, Any]] = []
        try:
            async with self.db.execute(
                "SELECT session_id, chunk_index, vec FROM session_chunk_vectors "
                "ORDER BY session_id, chunk_index"
            ) as cursor:
                async for session_id, chunk_index, raw in cursor:
                    vec = np.frombuffer(raw, dtype=np.float16)
                    if vec.shape[0] != expected_dim:
                        # A vector of another model's dimension is not comparable; the
                        # model_key check handles migration, this is the last guard.
                        logger.warning(
                            "chunk vector dim mismatch for %s#%s: expected %s, got %s",
                            session_id, chunk_index, expected_dim, vec.shape[0],
                        )
                        continue
                    results.append((session_id, chunk_index, vec))
        except Exception as e:
            logger.error(f"get_all_chunk_vectors failed: {e}")
        return results

    async def delete_chunk_vectors(self, session_id: str) -> None:
        """Drop a session's chunk vectors — called when the session itself is deleted."""
        try:
            await self.db.execute(
                "DELETE FROM session_chunk_vectors WHERE session_id = ?", (session_id,)
            )
            await self.db.commit()
        except Exception as e:
            logger.error(f"delete_chunk_vectors failed for {session_id}: {e}")

    async def save_session_summary(
        self, session_id: str, summary: str, coverage: float, anchor_count: int, ts: int
    ) -> None:
        """Store the summary of a session; the same text again changes nothing."""
        await self.db.execute(
            """INSERT INTO session_summaries
               (session_id, created_at, summary, coverage, anchor_count)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                   created_at = excluded.created_at, summary = excluded.summary,
                   coverage = excluded.coverage, anchor_count = excluded.anchor_count
               WHERE summary <> excluded.summary""",
            (session_id, ts, mask_secrets(summary), coverage, anchor_count),
        )
        await self.db.commit()

    async def get_last_session_summary(self) -> dict | None:
        """The newest stored summary, or None."""
        async with self.db.execute(
            "SELECT session_id, created_at, summary FROM session_summaries "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
        return dict(zip(("session_id", "created_at", "summary"), row)) if row else None

    async def insert_experience_vector(self, tag: str, charge: str,
                                       vec: bytes, dim: int, w0: float,
                                       ts: int, cap: int) -> None:
        try:
            await self.db.execute(
                """INSERT INTO experience_vectors
                   (tag, charge, vec, dim, w0, ts)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (tag, charge, vec, dim, w0, ts)
            )
            await self.db.execute(
                """DELETE FROM experience_vectors
                   WHERE id IN (
                       SELECT id FROM experience_vectors
                       WHERE tag = ? AND charge = ?
                       ORDER BY ts DESC LIMIT -1 OFFSET ?
                   )""",
                (tag, charge, cap)
            )
            await self.db.commit()
        except Exception as e:
            logger.error(f"insert_experience_vector failed: {e}")

    async def load_experience_vectors(self) -> list[dict]:
        results = []
        try:
            async with self.db.execute(
                """SELECT tag, charge, vec, dim, w0, ts
                   FROM experience_vectors"""
            ) as cursor:
                async for row in cursor:
                    results.append({
                        "tag": row[0],
                        "charge": row[1],
                        "vec": row[2],
                        "dim": row[3],
                        "w0": row[4],
                        "ts": row[5]
                    })
        except Exception as e:
            logger.error(f"load_experience_vectors failed: {e}")
        return results

    async def find_unprocessed_step_sessions(self, idle_before_ts: int) -> list[str]:
        results = []
        try:
            async with self.db.execute(
                """SELECT session_id
                   FROM session_steps
                   WHERE processed = 0
                   GROUP BY session_id
                   HAVING MAX(ts) < ?""",
                (idle_before_ts,)
            ) as cursor:
                async for row in cursor:
                    results.append(row[0])
        except Exception as e:
            logger.error(f"find_unprocessed_step_sessions failed: {e}")
        return results

    async def mark_steps_processed(self, session_id: str) -> None:
        try:
            await self.db.execute(
                "UPDATE session_steps SET processed = 1 WHERE session_id = ?",
                (session_id,)
            )
            await self.db.commit()
        except Exception as e:
            logger.error(f"mark_steps_processed failed: {e}")

    async def delete_anchors_by_session(self, session_id: str) -> None:
        """Delete all anchors associated with a specific session."""
        try:
            await self.db.execute("DELETE FROM anchors WHERE session_id = ?", (session_id,))
            await self.db.commit()
            logger.info(f"Anchors for session {session_id} deleted from SQLite")
        except Exception as e:
            logger.error(f"Failed to delete anchors for session {session_id}: {e}")
            raise

SQLiteStorage = DatabaseManager
