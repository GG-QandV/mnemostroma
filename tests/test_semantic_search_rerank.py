# SPDX-License-Identifier: FSL-1.1-MIT
"""TASK-013: rerank score assignment, query prefix, no-reranker distances.

All tests run on stubs — no real ONNX models.
calculate_score is replaced by identity so ordering reflects relevance only.
"""
from types import SimpleNamespace

import pytest

from mnemostroma.memory import search as search_mod
from mnemostroma.memory.search import semantic_search
from mnemostroma.memory.session_index import SessionBrief


class FakeLock:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def aencode(self, text: str) -> list[float]:
        self.calls.append(text)
        return [1.0, 0.0]


class FakeIndex:
    def __init__(self, labels: list[int], distances: list[float]) -> None:
        self._labels = labels
        self._distances = distances

    def get_current_count(self) -> int:
        return len(self._labels)

    def knn_query(
        self, vector: list[float], k: int = 20
    ) -> tuple[list[int], list[float]]:
        return list(self._labels), list(self._distances)


class StubReranker:
    """score() aligned to input order; rerank() returns sorted pairs."""

    def __init__(self, scores: list[float]) -> None:
        self._scores = scores
        self.score_calls: list[tuple[str, list[str]]] = []

    def score(self, query: str, candidates: list[str]) -> list[float]:
        self.score_calls.append((query, list(candidates)))
        return list(self._scores)

    def rerank(
        self, query: str, candidates: list[str]
    ) -> list[tuple[str, float]]:
        pairs = list(zip(candidates, self._scores, strict=True))
        return sorted(pairs, key=lambda p: -p[1])


def make_brief(sid: str, brief: str) -> SessionBrief:
    return SessionBrief(
        session_id=sid,
        brief=brief,
        tags=[],
        importance="background",
        score=0.0,
        resolution=0.5,
        created_at=0,
    )


def make_ctx(
    briefs_by_sid: dict[str, SessionBrief],
    id_to_sid: dict[int, str],
    labels: list[int],
    distances: list[float],
    reranker: object | None,
    embedder: FakeEmbedder,
    prefix: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        session_index=FakeIndex(labels, distances),
        models=SimpleNamespace(embedder=embedder, reranker=reranker),
        config=SimpleNamespace(
            manifest=SimpleNamespace(
                active_models={
                    "session_embedder": SimpleNamespace(query_prefix=prefix)
                }
            )
        ),
        current_intent_vector=None,
        index_lock=FakeLock(),
        id_to_sid=id_to_sid,
        ram_index=briefs_by_sid,
        persistence=None,
    )


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    log_calls: list = []

    async def fake_calculate_score(relevance, *args, **kwargs):
        return relevance

    async def fake_log_event(ctx, *args, **kwargs):
        entry: dict = {}
        if len(args) >= 3 and isinstance(args[2], dict):
            entry.update(args[2])
        entry.update(kwargs)
        log_calls.append(entry)
        return None

    monkeypatch.setattr(search_mod, "calculate_score", fake_calculate_score)
    monkeypatch.setattr(search_mod, "log_event", fake_log_event, raising=False)
    return {"log_calls": log_calls}


@pytest.mark.asyncio
async def test_most_relevant_candidate_comes_first(
    patched: dict[str, list],
) -> None:
    """KNN order A,B,C,D; reranker scores (input order) make C most relevant.

    Relevance is now mean(sigmoid, closeness): A/B/C have near-equal closeness
    (spread set by far D), so a strong reranker score still puts C first.
    """
    briefs = {
        "A": make_brief("A", "alpha"),
        "B": make_brief("B", "beta"),
        "C": make_brief("C", "gamma"),
        "D": make_brief("D", "delta"),
    }
    reranker = StubReranker([0.0, -5.0, 5.0, -5.0])
    ctx = make_ctx(
        briefs, {1: "A", 2: "B", 3: "C", 4: "D"}, [1, 2, 3, 4],
        [0.10, 0.11, 0.12, 0.90], reranker, FakeEmbedder(),
    )

    results = await semantic_search("query", ctx, k=4, top_n=4)

    assert results[0].session_id == "C"


@pytest.mark.asyncio
async def test_duplicate_briefs_each_get_own_score(
    patched: dict[str, list],
) -> None:
    """Identical brief texts: scores attach by position, not by text.

    Equal distances give equal closeness, so only the reranker (by position)
    separates X and Y under the averaged relevance.
    """
    briefs = {
        "X": make_brief("X", "same"),
        "Y": make_brief("Y", "same"),
    }
    reranker = StubReranker([-5.0, 5.0])
    ctx = make_ctx(
        briefs, {1: "X", 2: "Y"}, [1, 2], [0.2, 0.2],
        reranker, FakeEmbedder(),
    )

    results = await semantic_search("query", ctx, k=2, top_n=2)

    assert results[0].session_id == "Y"


@pytest.mark.asyncio
async def test_aencode_receives_query_without_prefix(
    patched: dict[str, list],
) -> None:
    """encode() adds query_prefix itself; search must pass the raw query."""
    briefs = {"A": make_brief("A", "alpha")}
    embedder = FakeEmbedder()
    ctx = make_ctx(
        briefs, {1: "A"}, [1], [0.1], StubReranker([0.0]),
        embedder, prefix="query: ",
    )

    await semantic_search("hello world", ctx, k=1, top_n=1)

    assert embedder.calls == ["hello world"]
    matrix_logs = [
        kw for kw in patched["log_calls"] if kw.get("prefix_used") is not None
    ]
    assert all(kw["prefix_used"] is True for kw in matrix_logs)  # the public build has no logs


@pytest.mark.asyncio
async def test_no_reranker_missing_label_keeps_distances(
    patched: dict[str, list],
) -> None:
    """Without reranker relevance is closeness over the surviving candidates.

    The missing label (distance 0.1) is excluded from the rescaling spread,
    so A (0.3) is nearest -> 1.0 and B (0.9) is farthest -> 0.0, instead of
    the old unscaled 1 - distance.
    """
    briefs = {
        "A": make_brief("A", "alpha"),
        "B": make_brief("B", "beta"),
    }
    ctx = make_ctx(
        briefs,
        {2: "A", 3: "B"},
        [1, 2, 3],
        [0.1, 0.3, 0.9],
        None,
        FakeEmbedder(),
    )

    results = await semantic_search("query", ctx, k=3, top_n=2)

    assert [r.session_id for r in results] == ["A", "B"]
    assert [r.score for r in results] == [
        pytest.approx(1.0),
        pytest.approx(0.0),
    ]


class _FakeTokenizer:
    def __init__(self) -> None:
        self.last_pair = ""

    def encode(self, query: str, doc: str) -> SimpleNamespace:
        self.last_pair = doc
        return SimpleNamespace(ids=[1], attention_mask=[1], type_ids=[0])


class _FakeSession:
    def __init__(
        self, tokenizer: _FakeTokenizer, scores: dict[str, float]
    ) -> None:
        self._tokenizer = tokenizer
        self._scores = scores

    def run(
        self, _output_names: object, _inputs: dict
    ) -> list[list[list[float]]]:
        pair = self._tokenizer.last_pair
        for doc, score in self._scores.items():
            if doc in pair:
                return [[[score]]]
        raise AssertionError(f"no fake score for pair: {pair}")


def test_rerank_still_returns_pairs_sorted_descending() -> None:
    """rerank() contract preserved: pairs sorted by score descending."""
    from mnemostroma.models.reranker import TinyBERTReranker

    scores = {"low doc": -1.0, "high doc": 3.0, "mid doc": 1.0}
    reranker = TinyBERTReranker("unused.onnx", "unused.json")
    reranker._loaded = True
    reranker.tokenizer = _FakeTokenizer()
    reranker.session = _FakeSession(reranker.tokenizer, scores)

    results = reranker.rerank("query", ["low doc", "high doc", "mid doc"])

    assert results == [
        ("high doc", 3.0),
        ("mid doc", 1.0),
        ("low doc", -1.0),
    ]
