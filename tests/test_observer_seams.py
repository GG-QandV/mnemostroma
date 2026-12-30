# SPDX-License-Identifier: FSL-1.1-MIT
"""What one step of the observer finds out must reach the steps after it."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import mnemostroma
from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.observer import pipeline
from mnemostroma.observer.pipeline import observer_pipeline
from mnemostroma.observer.utils import without_speaker_labels


class _Embedder:
    dim = 384

    class tokenizer:
        @staticmethod
        def encode(text, add_special_tokens=True):
            return SimpleNamespace(ids=text.split())

    def __init__(self):
        self.seen = []

    async def aencode(self, text):
        self.seen.append(text)
        return np.random.default_rng(len(text)).random(self.dim).astype(np.float32)


class _Ner:
    def __init__(self):
        self.calls = []

    async def extract_entities(self, text, threshold=0.5, use_model=True):
        self.calls.append((text, use_model))
        return []


def _observe(text):
    config = Config.load(Path(mnemostroma.__file__).parent / "config_default.json")
    ctx = SystemContext(config=config)
    ctx.models = SimpleNamespace(embedder=_Embedder(), ner=_Ner())
    brief = asyncio.run(observer_pipeline(text, "s1", ctx))
    return brief, ctx.models


LONG = "\n\n".join(f"абзац{i} " + "слово " * 100 for i in range(6))
EXCHANGE = "[user]\nКакую базу берём для проекта?\n[assistant]\nРешили взять PostgreSQL, порт 5433."


def test_chunk_vectors_of_a_long_text_reach_the_stored_session():
    brief, _ = _observe(LONG)
    assert len(brief.chunk_vectors) > 1


@pytest.mark.parametrize("text, model", [
    ("просто болтаем о погоде и кофе", False),
    ("встреча назначена на 12 марта", True),
])
def test_the_verdict_on_the_ner_model_is_obeyed(text, model):
    _, models = _observe(text)
    assert models.ner.calls == [(text, model)]


def test_an_exchange_is_stored_with_its_labels_and_analysed_without(monkeypatch):
    marked, marker = [], pipeline._marker

    async def spy(text, *args, **kwargs):
        marked.append(text)
        return await marker(text, *args, **kwargs)
    monkeypatch.setattr(pipeline, "_marker", spy)
    brief, models = _observe(EXCHANGE)

    assert brief.content_full == EXCHANGE
    assert brief.brief.startswith("Какую базу берём")
    for seen in [marked[0], models.ner.calls[0][0], *models.embedder.seen]:
        assert "[user]" not in seen and "[assistant]" not in seen


@pytest.mark.parametrize("text", [
    "Метка [user] внутри строки остаётся",
    "Пример формата:\n[user]\nвопрос",
    "[user] в той же строке",
    "[username]\nтекст",
    "",
])
def test_text_that_is_not_an_exchange_is_left_alone(text):
    assert without_speaker_labels(text) == text


def test_only_whole_label_lines_are_removed():
    assert without_speaker_labels("[user]\nчто значит [user]?\n[assistant]\nимя роли") == (
        "что значит [user]?\nимя роли"
    )
    assert without_speaker_labels("[user]\nвопрос\n[assistant]") == "вопрос\n"
    assert without_speaker_labels("[user]\r\nq\r\n[assistant]\r\na") == "q\r\na"
