# SPDX-License-Identifier: FSL-1.1-MIT
"""sentencepiece in place of `tokenizers` for the embedder: the same ids, or the old tokenizer."""
import io
import logging
import sys
from pathlib import Path

import pytest
from tokenizers import Tokenizer

from mnemostroma.models import embedder_tokenizer as et
from mnemostroma.models.embedding_utils import chunk_content

CONFIG = '{"tokenizer_class": "XLMRobertaTokenizer"}'
E5 = Path(__file__).resolve().parents[1] / "models" / "multilingual-e5-small"
needs_model = pytest.mark.skipif(not (E5 / "sentencepiece.bpe.model").is_file(), reason="model files not installed")

TEXTS = [
    "", " ", "   ", "привет", "  привет", "привет ", "привет \n\n", "a \n\n\t b", "query: решили перейти на PostgreSQL",
    "Рішення: дедлайн завтра о 15:00", "ok 👍🏽 é ﬁ", "漢字とかな", "a\x00b", "a\u200bb ", "x" * 3000,
    "def f(x):\n    return x  # comment\n", "| a | b |\n|---|---|\n", "https://example.com/a?b=c&d=%20",
    "Длинный текст с числами 12345.678 и словами. " * 200,
]


@pytest.fixture(scope="module")
def small(tmp_path_factory):
    """A tiny vocabulary, for machines without the model."""
    import sentencepiece
    out = io.BytesIO()
    words = ["the cat sat on the mat", "a dog ran to the cat", "решили взять базу", "база на диске"] * 20
    sentencepiece.SentencePieceTrainer.train(
        sentence_iterator=iter(words), model_writer=out, vocab_size=60, hard_vocab_limit=False, minloglevel=2)
    folder = tmp_path_factory.mktemp("model")
    (folder / "sentencepiece.bpe.model").write_bytes(out.getvalue())
    (folder / "tokenizer_config.json").write_text(CONFIG)
    return folder


@pytest.fixture(scope="module")
def both():
    return et.load_tokenizer(E5 / "tokenizer.json"), Tokenizer.from_file(str(E5 / "tokenizer.json"))


@needs_model
@pytest.mark.parametrize("special", [True, False])
@pytest.mark.parametrize("limit", [None, 512, 8])
def test_same_ids_as_before(both, special, limit):
    lean, old = both
    assert isinstance(lean, et.SentencePieceTokenizer)
    if limit:
        lean.enable_truncation(max_length=limit)
        old.enable_truncation(max_length=limit)
    else:
        lean._max_length = None
        old.no_truncation()
    for text in TEXTS:
        a, b = lean.encode(text, add_special_tokens=special), old.encode(text, add_special_tokens=special)
        assert a.ids == b.ids, repr(text[:40])
        assert (a.attention_mask, a.type_ids) == (b.attention_mask, b.type_ids)


@needs_model
def test_a_mark_written_in_the_text_is_text(both):
    """The old tokenizer took "</s>" in a page for the end of the sentence."""
    lean, _ = both
    lean._max_length = None
    ids = lean.encode("a <s> b </s> c").ids
    assert (ids.count(0), ids.count(2), ids[0], ids[-1]) == (1, 1, 0, 2)


@needs_model
def test_same_chunks_as_before(both):
    lean, old = both
    lean.enable_truncation(max_length=512)
    old.enable_truncation(max_length=512)
    text = "\n\n".join(f"Абзац {i}. " + "Слова про базу и поиск. " * (i % 40) for i in range(60))
    assert chunk_content(text, tokenizer=lean) == chunk_content(text, tokenizer=old)


def test_ids_of_a_small_vocabulary(small):
    import sentencepiece
    t = et.load_tokenizer(small / "tokenizer.json")
    raw = sentencepiece.SentencePieceProcessor(model_file=str(small / "sentencepiece.bpe.model"))
    plain = [i + 1 for i in raw.encode("the cat")]
    assert t.encode("the cat").ids == [0, *plain, 2]
    assert t.encode("the cat", add_special_tokens=False).ids == plain
    assert 3 in t.encode("the 漢").ids  # unknown
    t.enable_truncation(max_length=4)
    assert t.encode("the cat sat").ids == [0, *plain[:2], 2]
    assert len(t.encode("the cat sat", add_special_tokens=False).ids) == 4


@pytest.mark.parametrize("trouble", ["no file", "damaged file", "no library"])
def test_falls_back_to_the_old_tokenizer(small, tmp_path, monkeypatch, caplog, trouble):
    vocabulary = tmp_path / "sentencepiece.bpe.model"
    (tmp_path / "tokenizer_config.json").write_text(CONFIG)
    if trouble != "no file":
        vocabulary.write_bytes(b"junk" if trouble == "damaged file" else (small / vocabulary.name).read_bytes())
    if trouble == "no library":
        monkeypatch.setitem(sys.modules, "sentencepiece", None)
    opened = []
    monkeypatch.setattr(et, "Tokenizer", type("T", (), {"from_file": staticmethod(lambda p: opened.append(p) or "old")}))
    with caplog.at_level(logging.WARNING):
        assert et.load_tokenizer(tmp_path / "tokenizer.json") == "old"
    assert opened == [str(tmp_path / "tokenizer.json")]
    assert ("sentencepiece is not available" in caplog.text) == (trouble != "no file")


def test_folder_with_a_name_outside_ascii(small, tmp_path):
    folder = tmp_path / "Користувач"
    folder.mkdir()
    for name in ("sentencepiece.bpe.model", "tokenizer_config.json"):
        (folder / name).write_bytes((small / name).read_bytes())
    assert isinstance(et.load_tokenizer(folder / "tokenizer.json"), et.SentencePieceTokenizer)


@pytest.mark.parametrize("config, lean", [
    ('{"tokenizer_class": "XLMRobertaTokenizerFast"}', True), ('{"tokenizer_class": "CamembertTokenizer"}', False),
    ("{}", False), ("[]", False), ("junk", False), (None, False)])
def test_another_family_keeps_its_own_numbering(small, tmp_path, monkeypatch, config, lean):
    """CamemBERT uses the same file name; with our numbering its search would be noise."""
    (tmp_path / "sentencepiece.bpe.model").write_bytes((small / "sentencepiece.bpe.model").read_bytes())
    if config is not None:
        (tmp_path / "tokenizer_config.json").write_text(config)
    monkeypatch.setattr(et, "Tokenizer", type("T", (), {"from_file": staticmethod(lambda p: "old")}))
    assert isinstance(et.load_tokenizer(tmp_path / "tokenizer.json"), et.SentencePieceTokenizer) == lean
