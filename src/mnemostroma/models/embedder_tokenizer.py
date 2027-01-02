# SPDX-License-Identifier: FSL-1.1-MIT
"""The tokenizer of the embedder, in a fifth of the memory.

`tokenizers` holds the 250 000 pieces of multilingual-e5-small in 283 MB, `sentencepiece`,
for which that vocabulary was made, in 59 MB. Both give the same ids, so the stored vectors
stay valid.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from tokenizers import Tokenizer

logger = logging.getLogger(__name__)

_VOCABULARY = "sentencepiece.bpe.model"
# XLM-RoBERTa numbers the pieces one higher than the file does and puts its own marks first.
# Other families (CamemBERT) use the same file name with another numbering.
_FAMILY = "XLMRobertaTokenizer"
_START, _END, _UNKNOWN = 0, 2, 3
_SHIFT = 1


@dataclass(frozen=True)
class Encoded:
    """What the engine reads of an encoded text."""
    ids: list[int]

    @property
    def attention_mask(self) -> list[int]:
        return [1] * len(self.ids)

    @property
    def type_ids(self) -> list[int]:
        return [0] * len(self.ids)


class SentencePieceTokenizer:
    """The calls of `tokenizers.Tokenizer` that the engine and the chunker make."""

    def __init__(self, vocabulary: Path):
        import sentencepiece

        # Bytes, not a path: the library opens files itself, and a Windows home folder may
        # have a name outside ASCII.
        self._pieces = sentencepiece.SentencePieceProcessor(model_proto=vocabulary.read_bytes())
        self._space = self._pieces.piece_to_id("▁") + _SHIFT
        self._max_length: int | None = None

    def enable_truncation(self, max_length: int) -> None:
        self._max_length = max_length

    def encode(self, text: str, add_special_tokens: bool = True) -> Encoded:
        ids = [piece + _SHIFT if piece else _UNKNOWN for piece in self._pieces.encode(text)]
        # The library drops the space at the end, the model was fed one piece for it.
        if text and text[-1].isspace():
            ids.append(self._space)
        if self._max_length is not None:
            ids = ids[:self._max_length - (2 if add_special_tokens else 0)]
        return Encoded([_START, *ids, _END] if add_special_tokens else ids)


def _has_our_numbering(folder: Path) -> bool:
    try:
        config = json.loads((folder / "tokenizer_config.json").read_text(encoding="utf-8"))
        return str(config.get("tokenizer_class", "")).removesuffix("Fast") == _FAMILY
    except (OSError, ValueError, AttributeError):
        return False


def load_tokenizer(tokenizer_path: str | Path) -> Tokenizer | SentencePieceTokenizer:
    """The lean tokenizer if its vocabulary lies next to ``tokenizer.json``, else the usual one."""
    vocabulary = Path(tokenizer_path).with_name(_VOCABULARY)
    if vocabulary.is_file() and _has_our_numbering(vocabulary.parent):
        try:
            return SentencePieceTokenizer(vocabulary)
        except Exception as e:  # no wheel for this platform, a damaged file: memory, not function
            logger.warning("sentencepiece is not available, the embedder takes about 220 MB more: %r", e)
    return Tokenizer.from_file(str(tokenizer_path))
