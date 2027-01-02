# SPDX-License-Identifier: FSL-1.1-MIT
"""NER extraction using Standard BERT/DistilBERT ONNX (No Torch)."""
import logging
from typing import Any

from .hybrid_ner import HybridNER

logger = logging.getLogger(__name__)

class NERObserver:
    """Standard NER extractor using HybridNER (BERT + Regex).
    
    Adheres to Mnemostroma Rule 1: No torch, no transformers.
    Optimized for DistilBERT int8 models in 700MB budget environments.
    """
    def __init__(
        self,
        model_path: str,
        tokenizer_path: str,
        engine: str | None = None,
        entity_types: list[str] | None = None,
        **session_kwargs,
    ):
        self.model_path = model_path
        self.tokenizer_path = tokenizer_path
        self.model = HybridNER(
            model_path,
            tokenizer_path,
            engine=engine,
            entity_types=entity_types,
            **session_kwargs,
        )
        self._loaded = False
        
    def _load(self) -> None:
        """Initialize the HybridNER session."""
        if self._loaded:
            return
            
        try:
            self.model.load()
            self._loaded = True
            logger.info("Successfully loaded HybridNER (ONNX + Regex)")
        except Exception as e:
            logger.error(f"Failed to load HybridNER: {e}")
            raise

    async def extract_entities(
        self, text: str, threshold: float = 0.5, use_model: bool = True
    ) -> list[dict[str, Any]]:
        """Extract entities from text using HybridNER.
        
        Interface is async and uses executor for CPU-bound parts.
        """
        # Loading costs hundreds of MB; with the gate closed there is nothing to load for.
        if use_model and not self._loaded:
            self._load()

        try:
            # HybridNER.extract_entities is already async and uses executor
            entities = await self.model.extract_entities(
                text, threshold=threshold, use_model=use_model
            )
            return entities
        except Exception as e:
            logger.error(f"HybridNER extraction failed: {e}")
            raise

    def release_if_idle(self, seconds: float) -> bool:
        """Free the model if no text has needed it for ``seconds``; it comes back by itself."""
        return self.model.release_if_idle(seconds)

    def unload(self) -> None:
        """Release ONNX session after observer run to free ~200 MB in idle.

        No explicit gc.collect() here: a forced cyclic collect runs
        synchronously on the daemon's shared event loop and can destroy
        any pending asyncio Task held alive only via a reference cycle
        (e.g. a long-lived MITM tunnel task), aborting it mid-flight.
        Regular generational GC reclaims the ONNX session in due time.
        """
        if not self._loaded:
            return
        self.model.close(shutdown=True)
        self._loaded = False
        logger.debug("NERObserver unloaded (ONNX session released)")

# For backward compatibility during migration
GLiNERObserver = NERObserver
