# SPDX-License-Identifier: FSL-1.1-MIT
"""Span decoding for GLiNER — parity with the upstream torch decoder.

The upstream decoder cannot run here (torch is banned in this project), so these
tests pin the behaviour that a port can silently get wrong: the 1-based class
offset, the "end = start + width" convention, and the two overlap rules.
"""
import numpy as np
import pytest

from mnemostroma.models.gliner_decode import (
    Span,
    decode_spans,
    greedy_search,
    has_overlapping,
    has_overlapping_nested,
    is_nested,
    spans_to_entities,
)

ID_TO_CLASS = {1: "person", 2: "organization", 3: "location"}


def _logits(shape, hits):
    """Logits that are strongly negative everywhere except at `hits`."""
    arr = np.full(shape, -10.0, dtype=np.float32)
    for (s, k, c), value in hits.items():
        arr[s, k, c] = value
    return arr


# ── Overlap rules ────────────────────────────────────────────────────────────

def test_is_nested_both_directions():
    assert is_nested((0, 5), (1, 3))
    assert is_nested((1, 3), (0, 5))
    assert not is_nested((0, 2), (3, 5))


def test_flat_overlap_rejects_touching_spans():
    # end is inclusive, so (0,2) and (2,4) share word 2
    assert has_overlapping((0, 2, "a"), (2, 4, "b"))
    assert not has_overlapping((0, 2, "a"), (3, 4, "b"))


def test_flat_overlap_identical_span_depends_on_multi_label():
    assert has_overlapping((0, 2, "a"), (0, 2, "b"))
    assert not has_overlapping((0, 2, "a"), (0, 2, "b"), multi_label=True)


def test_nested_overlap_allows_containment():
    """Nested mode keeps "Bank of England" and "England" together."""
    assert not has_overlapping_nested((0, 4, "org"), (2, 3, "loc"))
    assert has_overlapping_nested((0, 3, "a"), (2, 5, "b"))  # partial overlap


# ── greedy_search ────────────────────────────────────────────────────────────

def test_greedy_keeps_higher_score_and_orders_by_position():
    spans = [
        Span(5, 6, "person", 0.7),
        Span(0, 2, "organization", 0.9),
        Span(1, 3, "location", 0.8),  # conflicts with the 0.9 one
    ]
    kept = greedy_search(spans, flat_ner=True)
    assert [(s.start, s.end) for s in kept] == [(0, 2), (5, 6)]


def test_greedy_nested_keeps_contained_span():
    spans = [Span(0, 4, "organization", 0.9), Span(2, 3, "location", 0.8)]
    assert len(greedy_search(spans, flat_ner=False)) == 2
    assert len(greedy_search(spans, flat_ner=True)) == 1


def test_greedy_multi_label_keeps_same_span_twice():
    spans = [Span(0, 1, "person", 0.9), Span(0, 1, "organization", 0.8)]
    assert len(greedy_search(spans, flat_ner=True, multi_label=True)) == 2
    assert len(greedy_search(spans, flat_ner=True, multi_label=False)) == 1


def test_greedy_empty_input():
    assert greedy_search([]) == []


# ── decode_spans ─────────────────────────────────────────────────────────────

def test_class_index_is_one_based():
    """Class 0 in the tensor is id 1 in the manifest — 0 is <pad> upstream."""
    logits = _logits((4, 3, 3), {(0, 0, 0): 5.0})
    spans = decode_spans(logits, num_words=4, id_to_class=ID_TO_CLASS, threshold=0.5)
    assert [s.entity_type for s in spans] == ["person"]


def test_end_is_start_plus_width():
    logits = _logits((5, 4, 3), {(1, 2, 1): 5.0})
    spans = decode_spans(logits, num_words=5, id_to_class=ID_TO_CLASS)
    assert (spans[0].start, spans[0].end) == (1, 3)
    assert spans[0].entity_type == "organization"


def test_spans_past_the_last_word_are_dropped():
    """width 3 from start 2 needs 6 words; only 4 exist."""
    logits = _logits((4, 4, 3), {(2, 3, 0): 5.0})
    assert decode_spans(logits, num_words=4, id_to_class=ID_TO_CLASS) == []


def test_threshold_filters_low_scores():
    logits = _logits((3, 2, 3), {(0, 0, 0): 0.2})  # sigmoid(0.2) = 0.55
    assert decode_spans(logits, 3, ID_TO_CLASS, threshold=0.5) != []
    assert decode_spans(logits, 3, ID_TO_CLASS, threshold=0.6) == []


def test_batch_of_one_is_accepted():
    logits = _logits((3, 2, 3), {(0, 0, 0): 5.0})
    batched = logits[np.newaxis, ...]
    assert decode_spans(batched, 3, ID_TO_CLASS) == decode_spans(logits, 3, ID_TO_CLASS)


def test_real_batch_is_rejected():
    logits = np.zeros((2, 3, 2, 3), dtype=np.float32)
    with pytest.raises(ValueError, match="single sample"):
        decode_spans(logits, 3, ID_TO_CLASS)


def test_wrong_rank_is_rejected():
    with pytest.raises(ValueError, match=r"\(L, K, C\)"):
        decode_spans(np.zeros((3, 2), dtype=np.float32), 3, ID_TO_CLASS)


def test_unknown_class_id_raises():
    """A type list shorter than the graph's class axis is a wiring bug, not noise."""
    logits = _logits((3, 2, 5), {(0, 0, 4): 5.0})
    with pytest.raises(ValueError, match="not in id_to_class"):
        decode_spans(logits, 3, ID_TO_CLASS)


def test_no_candidates_returns_empty():
    assert decode_spans(np.full((3, 2, 3), -10.0, dtype=np.float32), 3, ID_TO_CLASS) == []


def test_sigmoid_survives_extreme_logits():
    """Raw GLiNER logits reach the range where a naive exp() overflows."""
    logits = _logits((2, 2, 3), {(0, 0, 0): 800.0, (1, 0, 1): -800.0})
    spans = decode_spans(logits, num_words=2, id_to_class=ID_TO_CLASS)
    assert [s.entity_type for s in spans] == ["person"]
    assert spans[0].score == pytest.approx(1.0)


# ── spans_to_entities ────────────────────────────────────────────────────────

def test_entities_carry_char_offsets_and_text():
    text = "Иван Петров работает в Ozon"
    offsets = [(0, 4), (5, 11), (12, 20), (21, 22), (23, 27)]
    spans = [Span(0, 1, "person", 0.95), Span(4, 4, "organization", 0.9)]

    entities = spans_to_entities(spans, offsets, text)

    assert entities[0] == {
        "type": "person", "value": "Иван Петров", "score": 0.95, "start": 0, "end": 11,
    }
    assert entities[1]["value"] == "Ozon"


def test_entities_reject_span_outside_offsets():
    with pytest.raises(ValueError, match="outside word_offsets"):
        spans_to_entities([Span(0, 5, "person", 0.9)], [(0, 4)], "Иван")


# ── Stitching split dates ────────────────────────────────────────────────────

def test_adjacent_date_spans_are_joined():
    """The model splits "15 марта 2027" in two (round 14, Q-2); a bare year is not a fact."""
    from mnemostroma.models.gliner_decode import stitch_adjacent_spans

    spans = [
        Span(start=2, end=3, entity_type="date", score=0.91),
        Span(start=4, end=4, entity_type="date", score=0.77),
    ]
    joined = stitch_adjacent_spans(spans)

    assert len(joined) == 1
    assert (joined[0].start, joined[0].end) == (2, 4)
    assert joined[0].score == 0.77, "a span is only as certain as its least certain half"


def test_non_adjacent_dates_stay_separate():
    """A word between them — punctuation is its own word — means two dates, not one."""
    from mnemostroma.models.gliner_decode import stitch_adjacent_spans

    spans = [
        Span(start=0, end=1, entity_type="date", score=0.9),
        Span(start=3, end=3, entity_type="date", score=0.8),
    ]
    assert len(stitch_adjacent_spans(spans)) == 2


def test_adjacent_spans_of_other_types_are_left_alone():
    """"Иван Петров Мария Иванова" must not become one person."""
    from mnemostroma.models.gliner_decode import stitch_adjacent_spans

    spans = [
        Span(start=0, end=1, entity_type="person", score=0.99),
        Span(start=2, end=3, entity_type="person", score=0.98),
    ]
    assert len(stitch_adjacent_spans(spans)) == 2


def test_adjacent_spans_of_different_types_are_left_alone():
    from mnemostroma.models.gliner_decode import stitch_adjacent_spans

    spans = [
        Span(start=0, end=0, entity_type="date", score=0.9),
        Span(start=1, end=1, entity_type="person", score=0.9),
    ]
    assert len(stitch_adjacent_spans(spans)) == 2


def test_three_adjacent_date_spans_collapse_into_one():
    from mnemostroma.models.gliner_decode import stitch_adjacent_spans

    spans = [
        Span(start=0, end=0, entity_type="date", score=0.9),
        Span(start=1, end=1, entity_type="date", score=0.6),
        Span(start=2, end=2, entity_type="date", score=0.8),
    ]
    joined = stitch_adjacent_spans(spans)
    assert len(joined) == 1
    assert (joined[0].start, joined[0].end, joined[0].score) == (0, 2, 0.6)


def test_stitching_on_empty_input():
    from mnemostroma.models.gliner_decode import stitch_adjacent_spans

    assert stitch_adjacent_spans([]) == []
