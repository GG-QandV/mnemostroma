# SPDX-License-Identifier: FSL-1.1-MIT
"""The NER model leaves the memory when nobody writes, and comes back with the next text."""
import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from mnemostroma.conductor import Conductor
from mnemostroma.config import ResourcesConfig
from mnemostroma.core import ModelRegistry
from mnemostroma.models import footprint, gliner_engine
from mnemostroma.models.gliner_engine import EXPECTED_INPUTS, GLiNEREngine
from mnemostroma.models.hybrid_ner import HybridNER

TYPES = ["person"]


class Session:
    made = 0
    during_run = staticmethod(lambda: None)

    def __init__(self, *args, **kwargs):
        type(self).made += 1

    def get_inputs(self):
        return [SimpleNamespace(name=n) for n in EXPECTED_INPUTS]

    def run(self, _, feed):
        self.during_run()
        logits = np.full((1, int(feed["text_lengths"][0, 0]), 12, 1), -9.0, dtype=np.float32)
        logits[0, 0, 0, 0] = 9.0
        return [logits]


class Tokenizer:
    from_file = classmethod(lambda cls, path: cls())

    def enable_truncation(self, **kwargs): ...

    def encode(self, words, is_pretokenized):
        n = len(words)
        return SimpleNamespace(ids=[1] * n, attention_mask=[1] * n, word_ids=list(range(n)))


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(gliner_engine, "time", SimpleNamespace(monotonic=lambda: now.t))
    monkeypatch.setattr(gliner_engine.ort, "InferenceSession", Session)
    monkeypatch.setattr(gliner_engine, "Tokenizer", Tokenizer)
    monkeypatch.setattr(Session, "made", 0)
    footprint.reset()
    yield now
    footprint.reset()


@pytest.fixture
def engine(clock):
    return GLiNEREngine("m.onnx", "t.json")


def names(engine):
    return [e["value"] for e in engine.extract_entities("Иван пишет код", TYPES, 0.5)]


def test_released_after_the_limit_and_back_with_the_same_result(engine, clock, monkeypatch):
    trimmed = []
    monkeypatch.setattr(gliner_engine, "return_free_memory", lambda: trimmed.append(engine.session))
    before = names(engine)
    assert before == ["Иван"]
    clock.t += 599
    assert not engine.release_if_idle(600) and engine.session and not trimmed
    clock.t += 1
    assert engine.release_if_idle(600)
    assert engine.session is None and engine.tokenizer is None and trimmed == [None]
    assert not engine.release_if_idle(600)  # nothing left to free
    assert names(engine) == before and Session.made == 2
    assert not engine.release_if_idle(600)  # the clock starts anew


def test_the_memory_account_follows(engine, clock):
    assert list(footprint.snapshot()) == ["gliner:m.onnx"]
    engine.release_if_idle(0)
    assert footprint.snapshot() == {}
    names(engine)
    assert list(footprint.snapshot()) == ["gliner:m.onnx"]


def test_never_released_during_a_run(engine, clock, monkeypatch):
    seen = []

    def ask():
        thread = threading.Thread(target=lambda: seen.append(engine.release_if_idle(0)))
        thread.start()
        thread.join(5)
    monkeypatch.setattr(Session, "during_run", staticmethod(ask))
    assert names(engine) == ["Иван"] and seen == [False] and engine.session


def test_a_failed_reload_is_tried_again(engine, clock, monkeypatch):
    engine.release_if_idle(0)
    monkeypatch.setattr(gliner_engine.ort, "InferenceSession", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        names(engine)
    monkeypatch.setattr(gliner_engine.ort, "InferenceSession", Session)
    assert names(engine) == ["Иван"]


def test_closed_for_good(engine, clock):
    engine.close()
    with pytest.raises(RuntimeError, match="closed"):
        names(engine)
    assert Session.made == 1


def test_regex_entities_do_not_wake_the_model(clock):
    ner = HybridNER("m.onnx", "t.json", engine="gliner")
    assert ner.release_if_idle(0)
    found = asyncio.run(ner.extract_entities("Решили: перейти на PostgreSQL.", use_model=False))
    assert found and Session.made == 1


def test_bert_stays():
    assert HybridNER("m.onnx", "t.json").release_if_idle(0) is False


def test_the_registry_does_not_load_a_model_to_free_it():
    registry = ModelRegistry(SimpleNamespace(resources=SimpleNamespace(onnx_inter_threads=1, onnx_intra_threads=1)))
    assert registry.release_idle_ner(0) is False and registry._ner is None


def run_loop(minutes, release):
    conductor = Conductor.__new__(Conductor)
    conductor._stopping = False
    conductor.ctx = SimpleNamespace(
        config=SimpleNamespace(resources=SimpleNamespace(ner_idle_unload_min=minutes)),
        models=SimpleNamespace(release_idle_ner=lambda seconds: release(conductor, seconds)))
    asyncio.run(asyncio.wait_for(conductor._release_idle_ner(check_every=0), 5))


def test_the_daemon_asks_with_the_configured_time_and_survives_an_error(caplog):
    calls = []

    def release(conductor, seconds):
        calls.append((seconds, threading.current_thread() is threading.main_thread()))
        conductor._stopping = len(calls) == 2
        raise OSError("no")
    with caplog.at_level(logging.WARNING):
        run_loop(10, release)
    assert calls == [(600, False)] * 2  # in a worker thread: freeing takes time
    assert "was not released" in caplog.text


def test_zero_keeps_the_model():
    run_loop(0, lambda *a: pytest.fail("asked to free"))


def test_the_daemon_starts_the_loop_and_the_default_is_shipped():
    import mnemostroma
    root = Path(mnemostroma.__file__).parent
    assert 'spawn(self._release_idle_ner(), "ner_idle")' in (root / "conductor.py").read_text(encoding="utf-8")
    shipped = json.loads((root / "config_default.json").read_text(encoding="utf-8"))["resources"]["ner_idle_unload_min"]
    assert shipped == ResourcesConfig.__dataclass_fields__["ner_idle_unload_min"].default == 10
