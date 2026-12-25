# SPDX-License-Identifier: FSL-1.1-MIT
"""Input preparation for GLiNER.

The ONNX call itself needs real weights, which CI does not have. What is testable
here is everything around it — and it is where a port goes wrong quietly: the
prompt layout, the 1-indexed word mask that pools subtokens, and the span grid.
"""
import numpy as np
import pytest

from mnemostroma.models.gliner_engine import (
    EXPECTED_INPUTS,
    build_prompt,
    build_spans,
    build_words_mask,
    split_words,
)


# ── Word splitting ───────────────────────────────────────────────────────────

def test_split_words_keeps_offsets():
    words = split_words("Иван работает в Ozon")
    assert [w for w, _, _ in words] == ["Иван", "работает", "в", "Ozon"]
    assert words[0][1:] == (0, 4)
    assert words[-1][1:] == (16, 20)


def test_split_words_keeps_hyphenated_together():
    """Upstream treats hyphenated and underscored words as one token."""
    assert [w for w, _, _ in split_words("kebab-case snake_case")] == [
        "kebab-case", "snake_case",
    ]


def test_split_words_separates_punctuation():
    assert [w for w, _, _ in split_words("да, нет")] == ["да", ",", "нет"]


def test_split_words_on_empty_text():
    assert split_words("   ") == []


# ── Prompt ───────────────────────────────────────────────────────────────────

def test_prompt_layout():
    assert build_prompt(["person", "date"], "<<ENT>>", "<<SEP>>") == [
        "<<ENT>>", "person", "<<ENT>>", "date", "<<SEP>>",
    ]


def test_prompt_length_is_what_the_mask_skips():
    """len(prompt) is the offset the word mask subtracts — keep them in step."""
    types = ["a", "b", "c"]
    assert len(build_prompt(types, "<<ENT>>", "<<SEP>>")) == 2 * len(types) + 1


# ── Word mask ────────────────────────────────────────────────────────────────

def test_words_mask_indexes_text_words_from_one():
    # prompt = 3 words (ENT, type, SEP); then two text words, one split in two
    word_ids = [None, 0, 1, 2, 3, 3, 4, None]
    assert build_words_mask(word_ids, prompt_len=3) == [0, 0, 0, 0, 1, 0, 2, 0]


def test_words_mask_zeroes_prompt_and_specials():
    word_ids = [None, 0, 1, 2, None]
    assert build_words_mask(word_ids, prompt_len=3) == [0, 0, 0, 0, 0]


def test_words_mask_only_first_subtoken_carries_index():
    """subtoken_pooling='first': continuations must not pool into the word."""
    word_ids = [0, 1, 1, 1, 2]
    mask = build_words_mask(word_ids, prompt_len=0)
    assert mask == [1, 2, 0, 0, 3]
    assert mask.count(0) == 2


def test_words_mask_max_is_the_word_count():
    word_ids = [None, 0, 1, 2, 3, 4, 5, None]
    mask = build_words_mask(word_ids, prompt_len=3)
    assert max(mask) == 3      # words 3, 4, 5 of the sequence


# ── Span grid ────────────────────────────────────────────────────────────────

def test_span_grid_shapes_follow_the_export_spec():
    span_idx, span_mask = build_spans(num_words=4, max_width=3)
    assert span_idx.shape == (1, 12, 2)
    assert span_mask.shape == (1, 12)


def test_span_ends_are_inclusive_and_masked_past_the_text():
    span_idx, span_mask = build_spans(num_words=2, max_width=3)
    pairs = span_idx[0].tolist()
    assert pairs[:3] == [[0, 0], [0, 1], [0, 2]]
    # word 0 width 2 ends at word 2, which does not exist in a 2-word text
    assert span_mask[0].tolist() == [True, True, False, True, False, False]


def test_span_grid_single_word():
    span_idx, span_mask = build_spans(num_words=1, max_width=4)
    assert span_mask[0].tolist() == [True, False, False, False]
    assert span_idx[0][0].tolist() == [0, 0]


def test_span_grid_dtypes_match_the_graph():
    """span_idx is int64, span_mask is bool — ORT rejects anything else outright."""
    span_idx, span_mask = build_spans(3, 2)
    assert span_idx.dtype == np.int64
    assert span_mask.dtype == np.bool_


# ── Graph contract ───────────────────────────────────────────────────────────

def test_expected_inputs_match_upstream_export_spec():
    """Pinned against UniEncoderSpanGLiNER._get_onnx_input_spec (GLiNER 0.2.28)."""
    assert EXPECTED_INPUTS == (
        "input_ids", "attention_mask", "words_mask",
        "text_lengths", "span_idx", "span_mask",
    )


def test_engine_rejects_graph_with_missing_inputs(tmp_path, monkeypatch):
    """A differently-exported graph yields plausible spans, so it must fail loudly."""
    from mnemostroma.models import gliner_engine

    class _Input:
        def __init__(self, name):
            self.name = name

    class _FakeSession:
        def __init__(self, *_args, **_kwargs):
            pass

        def get_inputs(self):
            return [_Input("input_ids"), _Input("attention_mask")]

    monkeypatch.setattr(gliner_engine.ort, "InferenceSession", _FakeSession)

    with pytest.raises(ValueError, match="missing inputs"):
        gliner_engine.GLiNEREngine(
            model_path=tmp_path / "m.onnx", tokenizer_path=tmp_path / "t.json"
        )


def test_engine_rejects_unknown_optimization_level(tmp_path):
    from mnemostroma.models.gliner_engine import GLiNEREngine

    with pytest.raises(ValueError, match="graph_optimization_level"):
        GLiNEREngine(
            model_path=tmp_path / "m.onnx",
            tokenizer_path=tmp_path / "t.json",
            graph_optimization_level="ORT_TURBO",
        )


def test_default_optimization_level_is_measured_not_assumed(tmp_path, monkeypatch):
    """ORT_DISABLE_ALL: 179 MB cheaper for an identical output.

    Round 14 measured both halves of the question: with matched session options our
    engine matches upstream at either level (1.19e-07), and against the fp32 graph the
    two INT8 levels extract exactly the same entities. The first time this default was
    set it rested on an assumption and broke parity — hence this test.
    """
    from mnemostroma.models import gliner_engine

    captured = {}

    class _Input:
        def __init__(self, name):
            self.name = name

    class _FakeSession:
        def __init__(self, _path, opts, **_kwargs):
            captured["level"] = opts.graph_optimization_level

        def get_inputs(self):
            return [_Input(name) for name in gliner_engine.EXPECTED_INPUTS]

    monkeypatch.setattr(gliner_engine.ort, "InferenceSession", _FakeSession)
    monkeypatch.setattr(
        gliner_engine.Tokenizer, "from_file", staticmethod(lambda _p: object())
    )

    gliner_engine.GLiNEREngine(model_path=tmp_path / "m.onnx", tokenizer_path=tmp_path / "t.json")
    assert captured["level"] == gliner_engine.ort.GraphOptimizationLevel.ORT_DISABLE_ALL
