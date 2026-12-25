# SPDX-License-Identifier: FSL-1.1-MIT
"""The NER label map must come from the model, not from a constant.

A hardcoded 9-label map applied to a 7-label checkpoint (WikiANN: O + B/I x
PER/ORG/LOC, no DATE) shifts every id: PER is read as DATE, ORG as PER. Nothing
raises, nothing logs — the anchors just fill with confidently wrong types.
"""
import json

import numpy as np
import pytest

from mnemostroma.models.bert_ner import _DEFAULT_ID2LABEL, BertNER, _read_id2label

WIKIANN = {
    "0": "O",
    "1": "B-PER", "2": "I-PER",
    "3": "B-ORG", "4": "I-ORG",
    "5": "B-LOC", "6": "I-LOC",
}


def _write_model_dir(tmp_path, id2label, *, nested: bool):
    """Lay out a model dir in one of the two shapes the project ships."""
    root = tmp_path / "ner-model"
    weights_dir = root / "onnx" if nested else root
    weights_dir.mkdir(parents=True)
    weights = weights_dir / "model_int8.onnx"
    weights.write_bytes(b"not a real model")
    if id2label is not None:
        (root / "config.json").write_text(json.dumps({"id2label": id2label}))
    return str(weights)


def test_reads_id2label_next_to_weights(tmp_path):
    path = _write_model_dir(tmp_path, WIKIANN, nested=False)
    found = _read_id2label(path)
    assert found is not None
    mapping, source = found
    assert mapping == WIKIANN
    assert source.endswith("config.json")


def test_reads_id2label_one_level_up(tmp_path):
    """models/<name>/config.json with weights in models/<name>/onnx/."""
    path = _write_model_dir(tmp_path, WIKIANN, nested=True)
    found = _read_id2label(path)
    assert found is not None and found[0] == WIKIANN


def test_missing_config_returns_none(tmp_path):
    path = _write_model_dir(tmp_path, None, nested=True)
    assert _read_id2label(path) is None


def test_malformed_config_returns_none(tmp_path):
    path = _write_model_dir(tmp_path, WIKIANN, nested=True)
    (tmp_path / "ner-model" / "config.json").write_text("{ not json")
    assert _read_id2label(path) is None


def test_default_map_is_the_shipped_hrl_model():
    assert len(_DEFAULT_ID2LABEL) == 9
    assert _DEFAULT_ID2LABEL["1"] == "B-DATE"


def test_label_count_mismatch_raises(tmp_path):
    """A 7-label model under the 9-label default must fail loudly, not silently."""
    ner = BertNER(model_path=str(tmp_path / "m.onnx"), tokenizer_path=str(tmp_path / "t.json"))
    assert len(ner._id2label) == 9

    class _FakeSession:
        def get_inputs(self):
            return []

        def run(self, *_args, **_kwargs):
            # seq_len=4, num_labels=7 — WikiANN shape
            return [np.zeros((1, 4, 7), dtype=np.float32)]

    class _FakeEncoding:
        ids = [0, 1, 2, 3]
        attention_mask = [1, 1, 1, 1]
        type_ids = [0, 0, 0, 0]
        offsets = [(0, 1)] * 4
        tokens = ["a", "b", "c", "d"]

    class _FakeTokenizer:
        def encode(self, _text):
            return _FakeEncoding()

    ner._session = _FakeSession()
    ner._tokenizer = _FakeTokenizer()

    with pytest.raises(ValueError, match="label map mismatch"):
        ner.predict_entities("текст")


def _ner_with_labels(tmp_path, id2label, num_labels):
    """BertNER wired to fake session/tokenizer emitting `num_labels` logits."""
    ner = BertNER(model_path=str(tmp_path / "m.onnx"), tokenizer_path=str(tmp_path / "t.json"))
    ner._id2label = id2label
    ner._id2label_source = "test"

    class _FakeSession:
        def get_inputs(self):
            return []

        def run(self, *_args, **_kwargs):
            logits = np.zeros((1, 4, num_labels), dtype=np.float32)
            logits[0, 1, 1] = 10.0     # token 1 -> label id 1
            return [logits]

    class _FakeEncoding:
        ids = [0, 1, 2, 3]
        attention_mask = [1, 1, 1, 1]
        type_ids = [0, 0, 0, 0]
        offsets = [(0, 2), (3, 8), (9, 12), (13, 14)]
        tokens = ["<s>", "Иван", "тест", "</s>"]

    class _FakeTokenizer:
        def encode(self, _text):
            return _FakeEncoding()

    ner._session = _FakeSession()
    ner._tokenizer = _FakeTokenizer()
    return ner


def test_non_bio_labels_raise_with_context(tmp_path):
    """`LABEL_1` instead of `B-PER`: fail with the cause, not a bare unpack error."""
    ner = _ner_with_labels(tmp_path, {str(i): f"LABEL_{i}" for i in range(7)}, 7)
    with pytest.raises(ValueError, match="not in BIO format"):
        ner.predict_entities("Иван тест")


def test_seven_label_wikiann_map_extracts_person(tmp_path):
    """The 7-label WikiANN layout must work once id2label comes from the model."""
    ner = _ner_with_labels(tmp_path, dict(WIKIANN), 7)
    ents = ner.predict_entities("Иван Петров пришёл", threshold=0.0)
    assert [e["type"] for e in ents] == ["person"], ents
