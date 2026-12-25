# src/mnemostroma/observer/steps/embed_step.py
# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import numpy as np

from ...models.embedding_utils import MAX_CHUNKS_PER_SESSION, embed_session_text  # noqa: F401
from .base import PipelineContext

if TYPE_CHECKING:
    pass

logger = logging.getLogger("mnemostroma.observer.steps.embed")


class EmbedStep:
    """Step 1 Embed: session vector plus, for long texts, one vector per chunk.

    A single vector for a long text answers "what is this session about" and nothing
    finer: everything past the model window used to be truncated away. Chunk vectors
    are the second level of the index — they answer "where exactly", while the session
    vector stays what it was, the aggregate.
    """

    async def run(self, pctx: PipelineContext) -> PipelineContext:
        stripped = pctx.metadata.get("stripped", pctx.event.text.strip())

        if not (pctx.ctx.models and pctx.ctx.models.embedder):
            pctx.embedding = None
            return pctx

        embedder = pctx.ctx.models.embedder
        try:
            vec, chunk_vectors, dropped = await embed_session_text(embedder, stripped)
            if dropped:
                logger.warning(
                    "observer: text too long, %d last chunks not indexed", dropped
                )
                pctx.ctx.metrics["chunk_cap_hits"] = (
                    pctx.ctx.metrics.get("chunk_cap_hits", 0) + 1
                )
            if chunk_vectors:
                pctx.metadata["chunk_vectors_f32"] = chunk_vectors

            # USER: "embedding: bytes | None" in PipelineContext
            pctx.embedding = vec.astype(np.float16).tobytes()
            # Store redundant float32 for downstream tasks in pctx Metadata
            # (tuner/continuation might need it)
            pctx.metadata["embedding_f32"] = vec
        except Exception as e:
            logger.warning(f"observer: pre-embed failed: {e}")
            pctx.embedding = None
            pctx.metadata.pop("chunk_vectors_f32", None)

        return pctx
