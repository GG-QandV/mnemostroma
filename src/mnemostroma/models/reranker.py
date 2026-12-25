# SPDX-License-Identifier: FSL-1.1-MIT
"""Cross-encoder reranking using TinyBERT (ONNX)."""
import logging
import os

logger = logging.getLogger(__name__)

# Position limit of the BERT cross-encoder; longer pairs are truncated.
MAX_TOKENS = 512

class TinyBERTReranker:
    """ONNX wrapper for TinyBERT-L2-v2 cross-encoder.
    
    Reranks Top-20 retrieved candidates into Top-5 based on precise relevance.
    """
    def __init__(self, model_path: str, tokenizer_path: str):
        self.model_path = model_path
        self.tokenizer_path = tokenizer_path
        self.session = None
        self.tokenizer = None
        self._loaded = False
        
    def _load(self) -> None:
        if self._loaded:
            return
            
        try:
            from onnxruntime import InferenceSession
            from tokenizers import Tokenizer
            
            if not os.path.exists(self.model_path):
                raise FileNotFoundError(f"Reranker ONNX not found at {self.model_path}")
                
            if not os.path.exists(self.tokenizer_path):
                raise FileNotFoundError(f"Reranker Tokenizer not found at {self.tokenizer_path}")
                
            from . import footprint
            with footprint.measure(f"reranker:{self.model_path}"):
                self.session = InferenceSession(self.model_path)
            self.tokenizer = Tokenizer.from_file(self.tokenizer_path)
            self.tokenizer.enable_truncation(max_length=MAX_TOKENS)
            self._loaded = True
            logger.info("Successfully loaded TinyBERT Reranker ONNX")
        except Exception as e:
            logger.error(f"Failed to load TinyBERT ONNX: {e}")
            raise

    def score(self, query: str, candidates: list[str]) -> list[float]:
        """Raw relevance scores in input order (no sorting, no doc matching)."""
        if not candidates:
            return []

        if not self._loaded:
            self._load()

        try:
            scores: list[float] = []
            for doc in candidates:
                # Sentence pair: the tokenizer adds [CLS]/[SEP] and marks the
                # document with token_type_id 1.
                tokens = self.tokenizer.encode(query, doc)
                
                inputs = {
                    "input_ids": [tokens.ids],
                    "attention_mask": [tokens.attention_mask],
                    "token_type_ids": [tokens.type_ids]
                }
                
                # Model output is usually logits [1, 2] or similar regression score [1, 1]
                # Assuming standard cross-encoder softmax over binary classification
                outputs = self.session.run(None, inputs)[0][0]
                
                if len(outputs) > 1:
                    score = float(outputs[1]) # probability of relevant
                else:
                    score = float(outputs[0]) # regression raw score
                    
                scores.append(score)

            return scores

        except Exception as e:
            logger.error(f"Reranking failed: {e}")
            raise

    def rerank(self, query: str, candidates: list[str]) -> list[tuple[str, float]]:
        """Rerank candidates against query: sorted (doc, score) pairs, highest first."""
        raw_scores = self.score(query, candidates)
        pairs = list(zip(candidates, raw_scores, strict=True))
        return sorted(pairs, key=lambda x: -x[1])
