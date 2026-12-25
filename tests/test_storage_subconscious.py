import asyncio
import json
import numpy as np
import pytest
from pathlib import Path
from unittest.mock import Mock

from mnemostroma.storage.sqlite import init_db, DatabaseManager
from mnemostroma.memory.process_vec import build_process_vec

@pytest.fixture
async def db_manager(tmp_path):
    db_file = tmp_path / "test.db"
    
    class MockResources:
        sqlite_cache_mb = 64
        sqlite_mmap_mb = 256
        
    class MockStorage:
        sqlite_synchronous = "NORMAL"
        sqlite_auto_vacuum = "INCREMENTAL"
        sqlite_compress_threshold_mb = 500
        sqlite_archive_cutoff_years = 3
        async_flush_interval_sec = 5
        batch_flush_size = 50
        backup_interval_hours = 3
        session_repo = "new"
        
    class MockConfig:
        resources = MockResources()
        storage = MockStorage()
            
    cfg = MockConfig()
    db = await init_db(db_file, cfg)
    manager = DatabaseManager(db, cfg)
    yield manager
    await manager.db.close()

@pytest.mark.asyncio
async def test_session_steps_crud_and_idempotency(db_manager):
    # 1. session_steps: insert batch -> load, order, tags roundtrip
    rows = [
        {"session_id": "s1", "msg_index": 2, "ts": 1002, "importance": "critical", "tags": ["t2", "t3"], "outcome": None},
        {"session_id": "s1", "msg_index": 1, "ts": 1001, "importance": "background", "tags": ["t1"], "outcome": "success"}
    ]
    await db_manager.insert_session_steps(rows)
    
    loaded = await db_manager.load_session_steps("s1")
    assert len(loaded) == 2
    assert loaded[0]["msg_index"] == 1
    assert loaded[0]["tags"] == ["t1"]
    assert loaded[0]["outcome"] == "success"
    assert loaded[1]["msg_index"] == 2
    assert loaded[1]["tags"] == ["t2", "t3"]
    
    # 2. Idempotency
    await db_manager.insert_session_steps(rows)
    loaded_again = await db_manager.load_session_steps("s1")
    assert len(loaded_again) == 2  # no duplicates

@pytest.mark.asyncio
async def test_experience_vectors_f16_roundtrip(db_manager):
    # 3. f16 roundtrip
    f32_vec = np.array([0.1, -0.2, 0.3], dtype=np.float32)
    f16_bytes = f32_vec.astype(np.float16).tobytes()
    
    await db_manager.insert_experience_vector("tag1", "positive", f16_bytes, 3, 1.0, 1000, 50)
    
    loaded = await db_manager.load_experience_vectors()
    assert len(loaded) == 1
    
    loaded_f16 = np.frombuffer(loaded[0]["vec"], dtype=np.float16)
    loaded_f32 = loaded_f16.astype(np.float32)
    
    assert np.allclose(f32_vec, loaded_f32, atol=1e-3)

@pytest.mark.asyncio
async def test_experience_vectors_cap(db_manager):
    # 4. cap test
    f16_bytes = np.array([0.0], dtype=np.float16).tobytes()
    
    # Insert 15 items, cap=10
    cap = 10
    for i in range(15):
        await db_manager.insert_experience_vector("tag_cap", "negative", f16_bytes, 1, 1.0, 1000 + i, cap)
        
    loaded = await db_manager.load_experience_vectors()
    assert len(loaded) == 10
    
    # The oldest 5 should be evicted. The smallest remaining ts should be 1005.
    ts_list = [r["ts"] for r in loaded]
    assert min(ts_list) == 1005
    assert max(ts_list) == 1014

@pytest.mark.asyncio
async def test_experience_vectors_cap_isolation(db_manager):
    # 5. cap doesn't affect other charges or tags
    f16_bytes = np.array([0.0], dtype=np.float16).tobytes()
    
    await db_manager.insert_experience_vector("tag_other", "negative", f16_bytes, 1, 1.0, 100, 10)
    await db_manager.insert_experience_vector("tag_cap", "positive", f16_bytes, 1, 1.0, 100, 10)
    
    for i in range(15):
        await db_manager.insert_experience_vector("tag_cap", "negative", f16_bytes, 1, 1.0, 1000 + i, 10)
        
    loaded = await db_manager.load_experience_vectors()
    assert len(loaded) == 12  # 10 (tag_cap/negative) + 1 (tag_other/negative) + 1 (tag_cap/positive)

@pytest.mark.asyncio
async def test_find_unprocessed_step_sessions(db_manager):
    # 6. find_unprocessed_step_sessions
    rows = [
        {"session_id": "idle_s", "msg_index": 1, "ts": 100, "importance": "critical"},
        {"session_id": "fresh_s", "msg_index": 1, "ts": 500, "importance": "background"},
        {"session_id": "proc_s", "msg_index": 1, "ts": 100, "importance": "important"}
    ]
    await db_manager.insert_session_steps(rows)
    await db_manager.mark_steps_processed("proc_s")
    
    # idle_before_ts = 300
    unprocessed = await db_manager.find_unprocessed_step_sessions(300)
    assert len(unprocessed) == 1
    assert unprocessed[0] == "idle_s"

def test_build_process_vec():
    # 7. build_process_vec
    class MockEmbedder:
        def encode(self, text):
            return text
            
    embedder = MockEmbedder()
    step_log = [
        {"importance": "critical", "tags": ["a", "b"]},
        {"importance": "background", "tags": ["c", "a", "d"]}
    ]
    
    res = build_process_vec(step_log, embedder)
    assert res == "process: critical background topics: a b c d"
