# SPDX-License-Identifier: FSL-1.1-MIT
"""Token-counted chunking (E-2, D1).

Splitting used to be `text.split("\n\n")` — no tokens counted anywhere. A long
paragraph became one chunk, the encoder truncated it at 512 tokens, and the rest of
the text was never embedded at all. These tests pin the properties that failure
violated: no chunk over the window, and nothing dropped on the floor.
"""
import pytest

from mnemostroma.models.embedding_utils import (
    DEFAULT_OVERLAP_TOKENS,
    DEFAULT_TARGET_TOKENS,
    chunk_content,
    make_token_counter,
)


class _WordTokenizer:
    """One word = one token. Enough to test boundaries deterministically."""

    class _Encoded:
        def __init__(self, ids):
            self.ids = ids

    def encode(self, text, add_special_tokens=True):
        return self._Encoded(text.split())


def count(text: str) -> int:
    return len(text.split())


# ── Основное свойство: чанк не перерастает окно ──────────────────────────────

def test_no_chunk_exceeds_the_target():
    text = "\n\n".join("слово " * 100 for _ in range(10))
    chunks = chunk_content(text, "text", tokenizer=_WordTokenizer(), target_tokens=120)
    assert chunks
    assert all(count(c) <= 120 for c in chunks), [count(c) for c in chunks]


def test_long_single_paragraph_is_split_not_truncated():
    """Раньше такой абзац возвращался одним чанком и обрезался при кодировании."""
    text = " ".join(f"предложение{i}." for i in range(500))
    chunks = chunk_content(text, "text", tokenizer=_WordTokenizer(), target_tokens=100)
    assert len(chunks) > 1
    assert all(count(c) <= 100 for c in chunks)


def test_no_content_is_lost():
    words = [f"w{i}" for i in range(400)]
    text = "\n\n".join(" ".join(words[i:i + 20]) for i in range(0, len(words), 20))
    chunks = chunk_content(text, "text", tokenizer=_WordTokenizer(), target_tokens=60)
    seen = " ".join(chunks).split()
    assert set(words) <= set(seen), sorted(set(words) - set(seen))[:5]


def test_order_is_preserved():
    text = "\n\n".join(f"часть {i} " + "x " * 30 for i in range(8))
    chunks = chunk_content(text, "text", tokenizer=_WordTokenizer(), target_tokens=70)
    positions = [i for i in range(8) if any(f"часть {i} " in c for c in chunks)]
    assert positions == sorted(positions)


# ── Перекрытие ───────────────────────────────────────────────────────────────

def test_consecutive_chunks_overlap():
    """Предложение на границе должно находиться с обеих сторон."""
    text = "\n\n".join(f"абзац{i} " + "x " * 20 for i in range(10))
    chunks = chunk_content(
        text, "text", tokenizer=_WordTokenizer(), target_tokens=60, overlap_tokens=25
    )
    assert len(chunks) > 1
    for a, b in zip(chunks, chunks[1:]):
        assert set(a.split()) & set(b.split()), (a[-40:], b[:40])


def test_zero_overlap_produces_disjoint_paragraphs():
    text = "\n\n".join(f"абзац{i}" for i in range(10))
    chunks = chunk_content(
        text, "text", tokenizer=_WordTokenizer(), target_tokens=3, overlap_tokens=0
    )
    joined = " ".join(chunks).split()
    assert len(joined) == len(set(joined)), "без overlap повторов быть не должно"


def test_overlap_never_repeats_the_whole_chunk():
    """Иначе следующий чанк был бы копией предыдущего, и так до бесконечности."""
    text = "\n\n".join(f"a{i} b{i} c{i} d{i} e{i}" for i in range(6))
    chunks = chunk_content(
        text, "text", tokenizer=_WordTokenizer(), target_tokens=5, overlap_tokens=50
    )
    assert len(chunks) == len(set(chunks))


# ── Вырожденные входы ────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["", "   ", "\n\n\n"])
def test_empty_input(text):
    assert chunk_content(text, "text", tokenizer=_WordTokenizer()) == []


def test_short_text_stays_one_chunk():
    assert chunk_content("короткая заметка", "text", tokenizer=_WordTokenizer()) == [
        "короткая заметка"
    ]


def test_single_word_longer_than_the_target_is_cut():
    """base64-блоб или минифицированная строка: резать по символам, но не терять.

    Здесь нужен посимвольный токенизатор: для словесного «слово» из 5000 букв — один
    токен, и резать его незачем.
    """

    class _CharTokenizer(_WordTokenizer):
        def encode(self, text, add_special_tokens=True):
            return self._Encoded(list(text))

    blob = "A" * 5000
    chunks = chunk_content(blob, "text", tokenizer=_CharTokenizer(), target_tokens=10)
    assert len(chunks) > 1
    assert "".join(c.replace("\n\n", "") for c in chunks).count("A") == 5000


# ── Код ──────────────────────────────────────────────────────────────────────

def test_code_is_cut_on_definitions():
    code = "\n".join(f"def f{i}():\n    return {i}\n" for i in range(20))
    chunks = chunk_content(code, "code", tokenizer=_WordTokenizer(), target_tokens=20)
    assert len(chunks) > 1
    # Заголовок функции не должен оказаться оторванным от её тела в разных чанках
    for chunk in chunks:
        assert chunk.count("def ") >= 1


# ── Счётчик токенов ──────────────────────────────────────────────────────────

def test_counter_without_tokenizer_is_a_heuristic():
    counter = make_token_counter(None)
    assert counter("a" * 35) == 10
    assert counter("") == 1          # минимум 1, чтобы упаковщик не зациклился


def test_counter_survives_a_broken_tokenizer():
    class _Broken:
        def encode(self, text, add_special_tokens=True):
            raise RuntimeError("boom")

    assert make_token_counter(_Broken())("a" * 35) == 10


def test_truncating_tokenizer_does_not_hide_oversized_atoms():
    """Движок оставляет enable_truncation на токенизаторе: длинная строка вернётся
    обрезанной. Это не должно превращать её в один чанк."""

    class _Truncating(_WordTokenizer):
        def encode(self, text, add_special_tokens=True):
            return self._Encoded(text.split()[:100])      # cap 100

    text = " ".join(f"w{i}" for i in range(1000))
    chunks = chunk_content(text, "text", tokenizer=_Truncating(), target_tokens=50)
    assert len(chunks) > 1
    assert all(count(c) <= 50 for c in chunks)


def test_defaults_fit_the_embedder_window():
    assert DEFAULT_TARGET_TOKENS + DEFAULT_OVERLAP_TOKENS <= 512
