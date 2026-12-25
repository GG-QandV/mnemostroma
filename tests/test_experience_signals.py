import asyncio
import time
import pytest
import numpy as np

from mnemostroma.core import SystemContext, Config
from mnemostroma.storage.sqlite import init_db, DatabaseManager
from mnemostroma.storage.persistence import PersistenceLayer
from mnemostroma.memory.experience import ExperienceIndex
from mnemostroma.subconscious.evaluator import subconscious_evaluate
from mnemostroma.subconscious.dreamer import Dreamer

@pytest.fixture
async def memory_ctx(tmp_path):
    from pathlib import Path
    config_path = Path(__file__).parent.parent / "config.json"
    config = Config.load(config_path)
    # We must patch these specific fields for the test
    import dataclasses
    
    # Create a new ExperienceConfig overriding values
    new_exp = dataclasses.replace(
        config.experience,
        layer_enabled=True,
        process_vec_enabled=True,
        closure_idle_sec=0
    )
    # Since Config is frozen, we use object.__setattr__
    object.__setattr__(config, "experience", new_exp)
    
    db = await init_db(tmp_path / "test.db", config=config)
    db_manager = DatabaseManager(db, config)
    await db_manager.start()
    
    persistence = PersistenceLayer(db_manager)
    await persistence.start()
    
    # Needs a mock model embedder since we do build_process_vec
    class DummyEmbedder:
        async def aencode(self, text):
            return np.ones(config.search.embedding_dim, dtype=np.float32)
        def encode(self, text):
            return np.ones(config.search.embedding_dim, dtype=np.float32)
            
    class DummyModels:
        embedder = DummyEmbedder()
        
    ctx = SystemContext(config=config, db=db, persistence=persistence, models=DummyModels())
    ctx.experience_index = ExperienceIndex()
    yield ctx
    await db.close()

@pytest.mark.asyncio
async def test_evaluator_decay_formula(memory_ctx):
    # test_evaluator_decay_formula
    ctx = memory_ctx
    import dataclasses
    new_exp = dataclasses.replace(
        ctx.config.experience,
        negative_exp_lambda=0.1,
        negative_exp_resolution_floor=0.3
    )
    object.__setattr__(ctx.config, "experience", new_exp)

    
    now = int(time.time())
    
    ctx.experience_index.record_vec(["test"], np.ones(384, dtype=np.float32), "negative", 1.0, now)
    cluster = ctx.experience_index.get("test")
    cluster.session_count = 5 # above min_samples
    
    content_vec = np.ones(384, dtype=np.float32)
    
    # At now
    res_now = subconscious_evaluate(content_vec, ctx.experience_index, ctx.config, now)
    assert res_now["signal"] == "caution"
    score_now = res_now["score"]
    
    # 2 days old (lam=0.1) -> np.exp(-0.2) ≈ 0.818
    res_2d = subconscious_evaluate(content_vec, ctx.experience_index, ctx.config, now + 86400 * 2)
    score_2d = res_2d["score"]
    assert score_2d < score_now
    assert abs(score_2d - (score_now * np.exp(-0.2))) < 0.05
    
    # 100 days old -> should hit floor 0.3
    res_100d = subconscious_evaluate(content_vec, ctx.experience_index, ctx.config, now + 86400 * 100)
    score_100d = res_100d["score"]
    assert abs(score_100d - (score_now * 0.3)) < 0.05

@pytest.mark.asyncio
async def test_dreamer_idle_process_vec(memory_ctx):
    ctx = memory_ctx
    sid = "sid_test"
    
    steps = [
        {"session_id": sid, "msg_index": 1, "ts": 100, "importance": "high", "tags": ["tagA"], "outcome": None},
        {"session_id": sid, "msg_index": 2, "ts": 110, "importance": "high", "tags": ["tagA"], "outcome": None},
        {"session_id": sid, "msg_index": 3, "ts": 120, "importance": "high", "tags": ["tagB"], "outcome": None},
    ]
    await ctx.persistence.insert_session_steps(steps)
    
    # Dreamer restore
    class DummyConductor:
        def is_idle(self): return True
        
    dreamer = Dreamer(DummyConductor(), ctx)
    await dreamer._restore_step_logs()
    
    # Check if process_vec was created for tagA (dominant tag)
    vecs = await ctx.persistence.load_experience_vectors()
    assert len(vecs) == 1
    assert vecs[0]["tag"] == "tagA"
    assert vecs[0]["charge"] == "process"
    
    # Check that steps are marked processed
    unprocessed = await ctx.persistence.find_unprocessed_step_sessions(int(time.time()))
    assert len(unprocessed) == 0

@pytest.mark.asyncio
async def test_polarity_matrix_rules(memory_ctx):
    # test_polarity_matrix_rules: передача resolved_emotions с разными charge
    # Since polarity matrix is inside observer pipeline (persist_step), 
    # we simulate the state that goes into persist_step
    
    from mnemostroma.observer.steps.base import PipelineContext, IOEvent
    from mnemostroma.observer.steps.persist_step import PersistStep
    from mnemostroma.memory.session_index import SessionBrief
    from dataclasses import dataclass
    
    @dataclass
    class DummyCharge:
        value: str
    
    @dataclass
    class DummyEmotion:
        charge: DummyCharge
        intensity: float
        pending: bool = False

    ctx = memory_ctx
    import dataclasses
    new_exp = dataclasses.replace(ctx.config.experience, process_vec_enabled=False)
    object.__setattr__(ctx.config, "experience", new_exp)
    
    # Mock compress_text in persist_step
    import mnemostroma.observer.steps.persist_step as pstep
    old_compress = pstep.compress_text
    pstep.compress_text = lambda text, ents: ("test brief", ["test_polarity"])
    
    try:
        step = PersistStep()
        event = IOEvent(text="test", session_id="s1")
        pctx = PipelineContext(event=event, ctx=ctx)
        pctx.mark_result = None
        pctx.sb = SessionBrief(
            session_id="s1",
            brief="test",
            importance="background",
            score=0.5,
            resolution="open",
            created_at=int(time.time()),
            tags=["test_polarity"]
        )
        pctx.metadata["embedding_f32"] = np.ones(384, dtype=np.float32)

        # Rule 1: negative priority
        pctx.metadata["resolved_emotions"] = [
            DummyEmotion(DummyCharge("positive"), 0.8),
            DummyEmotion(DummyCharge("negative"), 0.9)
        ]
        await step.run(pctx)
        assert ctx.experience_index.get("test_polarity").negative_vecs[0][1] == 0.9 # w0 = 0.9

        # Rule 2: conflict flag -> negative 0.7 (set by tuner, not keyword noise)
        import mnemostroma.observer.steps.persist_step as ps_mod
        orig_tuner = ps_mod.tuner_check
        async def fake_tuner(sb, ctx):
            sb.conflict_flag = True
            return sb
        ps_mod.tuner_check = fake_tuner
        try:
            event2 = IOEvent(text="test2", session_id="s2")
            pctx2 = PipelineContext(event=event2, ctx=ctx)
            pctx2.mark_result = None
            pctx2.sb = SessionBrief(
                session_id="s2",
                brief="test",
                importance="background",
                score=0.5,
                resolution="open",
                created_at=int(time.time()),
                tags=["test_polarity2"],
            )
            pctx2.metadata["embedding_f32"] = np.ones(384, dtype=np.float32)
            pstep.compress_text = lambda text, ents: ("test brief", ["test_polarity2"])
            pctx2.metadata["conflict_signal"] = True
            await step.run(pctx2)
            assert ctx.experience_index.get("test_polarity2").negative_vecs[0][1] == 0.7
        finally:
            ps_mod.tuner_check = orig_tuner
    finally:
        pstep.compress_text = old_compress
