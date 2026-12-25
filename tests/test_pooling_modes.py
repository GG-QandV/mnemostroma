# SPDX-License-Identifier: FSL-1.1-MIT
"""Pooling modes and EnginePool identity.

Real-ONNX assertions are skipped when model files are absent (CI without models);
the pool-identity and validation tests run everywhere.
"""

import numpy as np
import pytest
from model_paths import MODELS_DIR

EMBEDDER_MODEL = MODELS_DIR / "multilingual-e5-small/onnx/model_int8.onnx"
EMBEDDER_TOKENIZER = MODELS_DIR / "multilingual-e5-small/tokenizer.json"

needs_models = pytest.mark.skipif(
    not EMBEDDER_MODEL.exists(),
    reason="Model files not present — run: mnemostroma install-models",
)


class _Def:
    """Minimal stand-in for ModelDefinition."""

    def __init__(self, path="m.onnx", tokenizer_path="t.json", dim=384,
                 pooling=None, query_prefix=None, max_length=512):
        self.path = path
        self.tokenizer_path = tokenizer_path
        self.dim = dim
        self.pooling = pooling
        self.query_prefix = query_prefix
        self.max_length = max_length
        self.graph_optimization_level = None
        self.disable_prepacking = False


# ── Dedup key ────────────────────────────────────────────────────────────────

def test_pool_key_separates_pooling_modes():
    from mnemostroma.models.engine_pool import EnginePool
    a = EnginePool._make_key(_Def(pooling="cls"))
    b = EnginePool._make_key(_Def(pooling="mean"))
    assert a != b, "same file with different pooling must not share an engine"


def test_pool_key_separates_query_prefixes():
    from mnemostroma.models.engine_pool import EnginePool
    a = EnginePool._make_key(_Def(query_prefix="query: "))
    b = EnginePool._make_key(_Def(query_prefix=""))
    assert a != b


def test_pool_key_identical_definitions_match():
    from mnemostroma.models.engine_pool import EnginePool
    assert EnginePool._make_key(_Def(pooling="cls")) == EnginePool._make_key(_Def(pooling="cls"))


def test_pool_key_none_pooling_is_mean():
    from mnemostroma.models.engine_pool import EnginePool
    assert EnginePool._make_key(_Def(pooling=None)) == EnginePool._make_key(_Def(pooling="mean"))


# ── Validation ───────────────────────────────────────────────────────────────

@needs_models
def test_unknown_pooling_raises():
    from mnemostroma.models.onnx_engine import ONNXEmbeddingEngine
    with pytest.raises(ValueError, match="pooling"):
        ONNXEmbeddingEngine(EMBEDDER_MODEL, EMBEDDER_TOKENIZER, dim=384, pooling="bogus")


@needs_models
def test_unknown_optimization_level_raises():
    from mnemostroma.models.onnx_engine import ONNXEmbeddingEngine
    with pytest.raises(ValueError, match="graph_optimization_level"):
        ONNXEmbeddingEngine(EMBEDDER_MODEL, EMBEDDER_TOKENIZER, dim=384,
                            graph_optimization_level="ORT_TURBO")


# ── Real inference ───────────────────────────────────────────────────────────

@needs_models
def test_cls_pooling_shape_dtype_and_norm():
    from mnemostroma.models.onnx_engine import ONNXEmbeddingEngine
    engine = ONNXEmbeddingEngine(EMBEDDER_MODEL, EMBEDDER_TOKENIZER, dim=384, pooling="cls")
    vec = engine.encode("семантическая память агента")
    assert vec.shape == (384,)
    assert vec.dtype == np.float16
    assert abs(float(np.linalg.norm(vec.astype(np.float32))) - 1.0) < 0.02
    engine.close()


@needs_models
def test_cls_and_mean_differ():
    """The two modes must produce genuinely different vectors on the same text."""
    from mnemostroma.models.onnx_engine import ONNXEmbeddingEngine
    text = "решили перейти на PostgreSQL, дедлайн завтра"
    cls_engine = ONNXEmbeddingEngine(EMBEDDER_MODEL, EMBEDDER_TOKENIZER, dim=384, pooling="cls")
    mean_engine = ONNXEmbeddingEngine(EMBEDDER_MODEL, EMBEDDER_TOKENIZER, dim=384, pooling="mean")
    a = cls_engine.encode(text).astype(np.float32)
    b = mean_engine.encode(text).astype(np.float32)
    assert float(a @ b) < 0.999, "cls and mean pooling returned the same vector"
    cls_engine.close()
    mean_engine.close()


@needs_models
def test_cls_matches_first_token_of_last_hidden_state():
    """CLS pooling must be exactly the L2-normalised first token."""
    from mnemostroma.models.onnx_engine import ONNXEmbeddingEngine
    engine = ONNXEmbeddingEngine(EMBEDDER_MODEL, EMBEDDER_TOKENIZER, dim=384, pooling="cls")
    text = "проверка первого токена"
    engine.tokenizer.enable_truncation(max_length=512)
    encoded = engine.tokenizer.encode(text)
    feed = {
        "input_ids": np.array([encoded.ids], dtype=np.int64),
        "attention_mask": np.array([encoded.attention_mask], dtype=np.int64),
    }
    if "token_type_ids" in [i.name for i in engine.session.get_inputs()]:
        feed["token_type_ids"] = np.array([encoded.type_ids], dtype=np.int64)
    expected = engine.session.run(None, feed)[0][0, 0, :][:384]
    expected = expected / np.linalg.norm(expected)
    got = engine.encode(text).astype(np.float32)
    assert float(expected @ got) > 0.999
    engine.close()
