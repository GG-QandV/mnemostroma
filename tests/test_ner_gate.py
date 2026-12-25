# SPDX-License-Identifier: FSL-1.1-MIT
"""The NER gate: when is the model worth its seconds.

Model NER is the most expensive step in the pipeline (~3.9 s on 512 tokens) and it
was running on 100% of observations, against a target of 0.3. The gate skips the
MODEL only — the regex half of HybridNER keeps running, it costs microseconds.
"""
import asyncio

import pytest

from mnemostroma.observer.filter import needs_model_ner


# ── Signals that open the gate ───────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Мы решили перейти на PostgreSQL",
    "розробку веде Іван Петренко",
    "deployed to Ozon last week",
])
def test_proper_noun_mid_sentence_opens_gate(text):
    assert needs_model_ner(text) == (True, "proper_noun")


@pytest.mark.parametrize("text", [
    "дедлайн 12.03.2026",
    "релиз 2026-09-17",
    "встреча 12 марта",
    "зустріч 3 квітня",
])
def test_dates_open_the_gate(text):
    """WikiANN-style models have no DATE class; GLiNER types it, so let it look."""
    assert needs_model_ner(text) == (True, "date_like")


def test_english_month_abbreviation_opens_the_gate():
    """«Sep» trips the proper-noun branch first — the reason differs, the verdict does not."""
    assert needs_model_ner("due 15 Sep")[0] is True


def test_precision_items_open_the_gate():
    assert needs_model_ner("короткий текст", ["https://example.com"]) == (
        True, "precision_items",
    )


def test_long_text_opens_the_gate():
    assert needs_model_ner("слово " * 100) == (True, "long_text")


# ── Signals that keep it closed ──────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "просто текст без имён",
    "ок",
    "сделал, проверил, работает",
])
def test_plain_lowercase_text_stays_closed(text):
    assert needs_model_ner(text) == (False, "none")


def test_sentence_initial_capitals_do_not_open_the_gate():
    """Otherwise every sentence would look like it holds a proper noun."""
    assert needs_model_ner("Привет. Как дела? Всё хорошо.") == (False, "none")


def test_empty_text_stays_closed():
    assert needs_model_ner("") == (False, "none")


def test_decision_is_deterministic():
    """No sampling to hit the target rate: memory that varies run to run is undebuggable."""
    text = "Мы решили перейти на PostgreSQL"
    assert {needs_model_ner(text) for _ in range(20)} == {(True, "proper_noun")}


# ── Regex half keeps running when the gate is closed ─────────────────────────

def test_closed_gate_still_returns_regex_entities():
    from mnemostroma.models.hybrid_ner import HybridNER

    ner = HybridNER.__new__(HybridNER)          # no ONNX session needed
    ner._engine = "bert"
    ner._model = None                            # would explode if the model ran

    entities = asyncio.run(
        ner.extract_entities("решили использовать: PostgreSQL", use_model=False)
    )

    types = {e["type"] for e in entities}
    assert "technology" in types, entities
    assert all(e["type"] != "person" for e in entities)


def test_open_gate_with_broken_model_still_returns_regex_entities():
    """A model failure degrades to regex; it must not swallow the whole step."""
    from mnemostroma.models.hybrid_ner import HybridNER

    ner = HybridNER.__new__(HybridNER)
    ner._engine = "bert"
    ner._model = None                            # predict_entities will raise

    entities = asyncio.run(
        ner.extract_entities("решили использовать: PostgreSQL", use_model=True)
    )
    assert "technology" in {e["type"] for e in entities}


# ── The gate is what makes the call rate observable ──────────────────────────

def test_analyze_filter_separates_gate_records_from_graded_ones():
    """Gate events carry needs_ner, importance is graded later — one component, two shapes."""
    from mnemostroma.tools.logs import AnalysisReport, analyze_filter

    logs = [
        {"component": "observer.filter", "data": {"needs_ner": True, "reason": "proper_noun"}},
        {"component": "observer.filter", "data": {"needs_ner": False, "reason": "none"}},
        {"component": "observer.filter", "data": {"needs_ner": False, "reason": "none"}},
        {"component": "observer.filter", "data": {"importance": "background"}},
        {"component": "observer.filter", "data": {"importance": "operational"}},
    ]
    report = AnalysisReport()
    analyze_filter(logs, report)

    assert report.filter_stats["ner_call_rate_actual"] == 0.333
    assert report.filter_stats["background_percent"] == 50.0
    assert report.filter_stats["ner_gate_reasons"] == {"proper_noun": 1, "none": 2}


def test_analyze_filter_without_graded_records_raises_no_warning():
    """Gate-only logs must not report a 0% background rate and warn on it."""
    from mnemostroma.tools.logs import AnalysisReport, analyze_filter

    report = AnalysisReport()
    analyze_filter(
        [{"component": "observer.filter", "data": {"needs_ner": True, "reason": "date_like"}}],
        report,
    )
    assert report.filter_stats["background_percent"] is None
    assert report.warnings == []
