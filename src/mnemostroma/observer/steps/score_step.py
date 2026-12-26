# src/mnemostroma/observer/steps/score_step.py
# SPDX-License-Identifier: FSL-1.1-MIT
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import numpy as np

from ...memory.scoring import calculate_score, get_importance_weight
from .base import PipelineContext

if TYPE_CHECKING:
    pass

logger = logging.getLogger("mnemostroma.observer.steps.score")


_OLDEST_CAPTURE_SEC = 90 * 86400


def _capture_time(observed_at: float | None) -> int:
    """When the text was captured; an impossible time (wrong clock) means now."""
    now = time.time()
    if observed_at is None or not now - _OLDEST_CAPTURE_SEC <= observed_at <= now:
        return int(now)
    return int(observed_at)


class ScoreStep:
    """Step 5: Calculate session score (Profile A: Write)."""

    async def run(self, pctx: PipelineContext) -> PipelineContext:
        score_start = time.time()
        
        # Calculate Relevance
        relevance = 0.5
        # Use float32 embedding from metadata for dot product
        embedding_f32 = pctx.metadata.get("embedding_f32")
        if pctx.event.intent_vector is not None and embedding_f32 is not None:
            relevance = float(np.dot(embedding_f32, pctx.event.intent_vector))
            
        created_at = _capture_time(pctx.event.observed_at)
        pctx.metadata["created_at"] = created_at
        
        # Mapping float importance to string if not already set
        importance_str = pctx.importance or "background"

        pctx.score = await calculate_score(
            relevance,
            created_at,
            importance_str,
            pctx.ctx,
            profile="write"
        )

        # Calculate components for logging (from real inputs, not hardcoded)
        I = get_importance_weight(importance_str, pctx.ctx)
        age_days = (time.time() - created_at) / 86400
        T = float(np.exp(-pctx.ctx.config.score.temporal_decay_lambda * age_days))

        # Log Score (v1.0 Point #4) — only anomalies in safe mode, all in debug
        _log_cfg = getattr(getattr(pctx.ctx, "config", None), "logging", None)
        _log_mode = getattr(_log_cfg, "mode", "safe")
        _is_anomaly = pctx.score < 0.25 or pctx.score > 0.95
        if _log_mode == "debug" or _is_anomaly:
            pass
        
        return pctx
