# SPDX-License-Identifier: FSL-1.1-MIT
"""Which NER engine the manifest selects.

Two engines answer the same question differently: `bert` has its labels baked into
the weights, `gliner` takes them in the prompt. The switch is one manifest field,
which is also what makes a rollback instant — so it has to be unambiguous.
"""
import asyncio

import pytest

from mnemostroma.config import ModelDefinition
from mnemostroma.models.hybrid_ner import DEFAULT_ENTITY_TYPES, HybridNER


class _FakeModel:
    """Stands in for either engine; records how it was called."""

    def __init__(self, *args, **kwargs):
        self.init_kwargs = kwargs
        self.calls: list[tuple] = []

    def extract_entities(self, text, entity_types, threshold):
        self.calls.append(("gliner", text, tuple(entity_types), threshold))
        return [{"type": entity_types[0], "value": "X", "score": 0.9, "start": 0, "end": 1}]

    def predict_entities(self, text, threshold):
        self.calls.append(("bert", text, threshold))
        return [{"type": "person", "value": "X", "score": 0.9, "start": 0, "end": 1}]

    def close(self, **kwargs):
        self.calls.append(("close", kwargs))


@pytest.fixture
def fake_engines(monkeypatch):
    import mnemostroma.models.hybrid_ner as hybrid
    from mnemostroma.models import gliner_engine

    monkeypatch.setattr(hybrid, "BertNER", _FakeModel)
    monkeypatch.setattr(gliner_engine, "GLiNEREngine", _FakeModel)


# ── Selection ────────────────────────────────────────────────────────────────

def test_default_engine_is_bert(fake_engines):
    """No field in the manifest means the shipped model — that is the rollback path."""
    ner = HybridNER("m.onnx", "t.json")
    assert ner._engine == "bert"


def test_gliner_engine_selected_by_manifest(fake_engines):
    ner = HybridNER("m.onnx", "t.json", engine="gliner")
    assert ner._engine == "gliner"


def test_unknown_engine_raises(fake_engines):
    """A typo must not fall back quietly: entities would keep coming, just without ru/uk."""
    with pytest.raises(ValueError, match="Unknown NER engine"):
        HybridNER("m.onnx", "t.json", engine="glinr")


# ── What each engine is asked ────────────────────────────────────────────────

def test_gliner_is_asked_for_the_configured_types(fake_engines):
    types = ["person", "date"]
    ner = HybridNER("m.onnx", "t.json", engine="gliner", entity_types=types)

    asyncio.run(ner.extract_entities("Иван приехал 3 мая", threshold=0.4))

    kind, _text, asked, threshold = ner._model.calls[0]
    assert kind == "gliner"
    assert asked == ("person", "date")
    assert threshold == 0.4


def test_gliner_without_configured_types_uses_the_defaults(fake_engines):
    ner = HybridNER("m.onnx", "t.json", engine="gliner")
    assert ner._entity_types == DEFAULT_ENTITY_TYPES
    assert "person" in DEFAULT_ENTITY_TYPES and "date" in DEFAULT_ENTITY_TYPES


def test_defaults_exclude_types_the_model_cannot_deliver():
    """Round 11 measured these on real weights; keeping them would only add noise.

    decision/prohibition never fired at all — they belong to the regex half, which
    is where they have always come from.
    """
    for noisy in ("artifact", "concept", "question"):
        assert noisy not in DEFAULT_ENTITY_TYPES
    for regex_owned in ("decision", "prohibition"):
        assert regex_owned not in DEFAULT_ENTITY_TYPES


def test_regex_half_still_covers_decisions_and_prohibitions(fake_engines):
    """Dropping them from the model types must not drop them from the output."""
    ner = HybridNER("m.onnx", "t.json", engine="gliner")
    ner._model.extract_entities = lambda *a, **kw: []      # model contributes nothing

    entities = asyncio.run(ner.extract_entities(
        "Решили использовать PostgreSQL. Запрещено хранить токены в localStorage",
    ))

    types = {e["type"] for e in entities}
    assert "decision" in types, entities
    assert "prohibition" in types, entities


def test_bert_is_called_without_types(fake_engines):
    """Token classification cannot be asked for types — its labels are in the weights."""
    ner = HybridNER("m.onnx", "t.json", engine="bert", entity_types=["person"])

    asyncio.run(ner.extract_entities("Иван приехал", threshold=0.5))

    assert ner._model.calls[0][0] == "bert"


# ── Lifecycle ────────────────────────────────────────────────────────────────

def test_close_outside_shutdown_raises_for_gliner(fake_engines):
    ner = HybridNER("m.onnx", "t.json", engine="gliner")
    with pytest.raises(RuntimeError, match="outside shutdown"):
        ner.close()


def test_close_on_shutdown_releases_gliner(fake_engines):
    ner = HybridNER("m.onnx", "t.json", engine="gliner")
    ner.close(shutdown=True)
    assert ("close", {}) in ner._model.calls


# ── Manifest contract ────────────────────────────────────────────────────────

def test_model_definition_carries_engine_and_types():
    """Both fields come straight from models_manifest.json (ModelDefinition(**m_data))."""
    m_def = ModelDefinition(
        path="models/gliner/model_quantized.onnx",
        tokenizer_path="models/gliner/tokenizer.json",
        engine="gliner",
        entity_types=["person", "organization"],
    )
    assert m_def.engine == "gliner"
    assert m_def.entity_types == ["person", "organization"]


def test_model_definition_defaults_keep_current_behaviour():
    m_def = ModelDefinition(path="models/distilbert-ner/onnx/model_int8.onnx")
    assert m_def.engine is None          # -> "bert" in HybridNER
    assert m_def.entity_types is None


# ── Манифест после I-3 ───────────────────────────────────────────────────────

def test_shipped_manifest_selects_gliner():
    """Переключение active_models.ner — это и есть I-3; откат тут же, одной строкой."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "models_manifest.json").read_text(encoding="utf-8"))
    ner = manifest["active_models"]["ner"]

    assert ner["engine"] == "gliner"
    assert ner["entity_types"] == DEFAULT_ENTITY_TYPES
    # Уровень зафиксирован в манифесте, а не только дефолтом движка: 179 MB при
    # идентичном выходе (раунд 14, Q-2), и правка кода не должна это тихо отменить.
    assert ner["graph_optimization_level"] == "ORT_DISABLE_ALL"
    assert manifest["download_bundles"]["gliner-small-v25"]["files"] == [
        "model_quantized.onnx", "tokenizer.json",
        "tokenizer_config.json", "gliner_config.json",
    ]
    # _install_models тянет ВСЕ бандлы, а не только активные, поэтому оставленный
    # distilbert стоил бы каждому пользователю 130 MB мёртвого груза.
    assert "distilbert-ner" not in manifest["download_bundles"]


def test_manifest_copies_stay_in_sync():
    """Две копии манифеста — расхождение означало бы разное поведение пакета и репо."""
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    a = json.loads((root / "models_manifest.json").read_text(encoding="utf-8"))
    b = json.loads((root / "src/mnemostroma/models_manifest.json").read_text(encoding="utf-8"))
    assert a == b
