# SPDX-License-Identifier: FSL-1.1-MIT
import unittest
import asyncio
import numpy as np
import aiosqlite
from pathlib import Path
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.config import Config

class TestDimMigration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Use in-memory DB for tests
        self.db = await init_db(":memory:")
        self.config = Config.load(Path(__file__).parent.parent / "config.json")
        self.db_manager = DatabaseManager(self.db, self.config)

    async def asyncTearDown(self):
        await self.db.close()

    async def test_dim_migration_keeps_memory_on_mismatch(self):
        """Texts survive a dimension change (768 -> 384); stale vectors are not used."""
        # 1. Insert 768-dim embedding (old model)
        vec_768 = np.random.rand(768).astype(np.float16)
        await self.db.execute(
            "INSERT INTO sessions (session_id, embedding, brief) VALUES (?, ?, ?)",
            ("old_session", vec_768.tobytes(), "Old Brief")
        )
        await self.db.execute(
            "INSERT INTO content_blocks (content_id, session_id) VALUES (?, ?)",
            ("old_content", "old_session")
        )
        await self.db.commit()

        # Verify data exists
        row = await self.db.execute_fetchall("SELECT COUNT(*) FROM sessions")
        self.assertEqual(row[0][0], 1)

        # 2. Run migration check with expected_dim=384
        await self.db_manager.check_embedding_dim(384)

        # 3. Nothing is deleted, the vector stays on disk but is not loaded
        row = await self.db.execute_fetchall("SELECT brief, length(embedding) FROM sessions")
        self.assertEqual(tuple(row[0]), ("Old Brief", 768 * 2))
        row = await self.db.execute_fetchall("SELECT COUNT(*) FROM content_blocks")
        self.assertEqual(row[0][0], 1)
        self.assertEqual(await self.db_manager.get_all_embeddings(384), [])

    async def test_dim_migration_preserves_on_match(self):
        """Does NOT wipe if dimensions match."""
        # 1. Insert 384-dim embedding
        vec_384 = np.random.rand(384).astype(np.float16)
        await self.db.execute(
            "INSERT INTO sessions (session_id, embedding, brief) VALUES (?, ?, ?)",
            ("new_session", vec_384.tobytes(), "New Brief")
        )
        await self.db.commit()

        # 2. Run migration check with expected_dim=384
        await self.db_manager.check_embedding_dim(384)

        # 3. Assert data is preserved
        row = await self.db.execute_fetchall("SELECT COUNT(*) FROM sessions")
        self.assertEqual(row[0][0], 1, "Data should be preserved when dimensions match")

if __name__ == "__main__":
    unittest.main()
