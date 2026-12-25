# SPDX-License-Identifier: FSL-1.1-MIT
"""Index invalidation when the embedder changes (same dimension, different model).

check_embedding_dim() only catches a dimension change; a 384 -> 384 model swap
leaves readable but incomparable vectors behind. check_embedding_model() closes
that hole — without ever destroying memory that can still be re-embedded.
"""
import unittest
from pathlib import Path

import numpy as np

from mnemostroma.config import Config
from mnemostroma.storage.sqlite import DatabaseManager, init_db

GRANITE = "granite-embedding-97m-multilingual-r2-int8"


class _Ctx:
    def __init__(self):
        self.metrics: dict = {}


class TestEmbeddingModelMigration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await init_db(":memory:")
        self.config = Config.load(Path(__file__).parent.parent / "config.json")
        self.ctx = _Ctx()
        self.dm = DatabaseManager(self.db, self.config, ctx=self.ctx)

    async def asyncTearDown(self):
        await self.db.close()

    async def _insert_session(self, sid: str, model: str, content_full: str | None):
        await self.db.execute(
            "INSERT INTO sessions (session_id, embedding, brief, content_full, "
            "embedding_model_version) VALUES (?, ?, ?, ?, ?)",
            (sid, np.random.rand(384).astype(np.float16).tobytes(), "brief",
             content_full, model),
        )
        await self.db.commit()

    async def test_no_wipe_when_texts_are_recoverable(self):
        """Model changed but session texts survive → re-embed, never wipe."""
        await self._insert_session("s1", "multilingual-e5-small", "полный текст сессии")
        wiped = await self.dm.check_embedding_model(GRANITE)

        # True now means "re-embedding pending", not "data was wiped".
        self.assertTrue(wiped)
        rows = await self.db.execute_fetchall("SELECT COUNT(*) FROM sessions")
        self.assertEqual(rows[0][0], 1, "memory must survive: texts are recoverable")
        self.assertTrue(self.ctx.metrics.get("embedding_migration_pending"))

    async def test_no_wipe_when_no_source_text(self):
        """Model changed and no source text → brief still survives; never wipe."""
        await self._insert_session("s1", "multilingual-e5-small", None)
        wiped = await self.dm.check_embedding_model(GRANITE)

        self.assertTrue(wiped)  # pending, not wiped
        rows = await self.db.execute_fetchall("SELECT COUNT(*) FROM sessions")
        self.assertEqual(rows[0][0], 1)

    async def test_matching_model_is_a_noop(self):
        await self._insert_session("s1", GRANITE, "текст")
        wiped = await self.dm.check_embedding_model(GRANITE)

        self.assertFalse(wiped)
        rows = await self.db.execute_fetchall("SELECT COUNT(*) FROM sessions")
        self.assertEqual(rows[0][0], 1)

    async def test_registry_not_updated_while_pending(self):
        """Pending re-embedding must not register the new model as current."""
        await self._insert_session("s1", "multilingual-e5-small", None)
        await self.dm.check_embedding_model(GRANITE)

        rows = await self.db.execute_fetchall(
            "SELECT model_key FROM embedding_model_registry WHERE is_current = 1"
        )
        self.assertEqual(rows, [])

    async def test_second_run_still_pending_and_never_wipes(self):
        await self._insert_session("s1", "multilingual-e5-small", None)
        self.assertTrue(await self.dm.check_embedding_model(GRANITE))
        self.assertTrue(await self.dm.check_embedding_model(GRANITE))
        rows = await self.db.execute_fetchall("SELECT COUNT(*) FROM sessions")
        self.assertEqual(rows[0][0], 1)

    async def test_empty_db_registers_active_model(self):
        self.assertFalse(await self.dm.check_embedding_model(GRANITE))
        rows = await self.db.execute_fetchall(
            "SELECT model_key FROM embedding_model_registry WHERE is_current = 1"
        )
        self.assertEqual([r[0] for r in rows], [GRANITE])

    async def test_default_key_comes_from_manifest(self):
        """Rows are stamped with the active model, not a hardcoded literal."""
        self.assertEqual(self.dm._embedding_model_key, "multilingual-e5-small")


if __name__ == "__main__":
    unittest.main()
