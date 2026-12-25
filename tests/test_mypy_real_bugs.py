# SPDX-License-Identifier: FSL-1.1-MIT
"""Regression tests for MY-1..MY-5 (mypy/audit findings)."""
from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest


def _fake_ctx_with_index():
    index = MagicMock()
    index.get_current_count.return_value = 1
    index.knn_query.return_value = ([], [])
    ctx = SimpleNamespace(
        session_index=index,
        ram_index={},
        id_to_sid={},
        anchor_index=None,
        config=SimpleNamespace(manifest=None),
    )
    return ctx


# MY-1: missing embedding must not crash continuation detection
def test_my1_detect_continuation_none_embedding_returns_new():
    from mnemostroma.observer.continuation_detector import detect_continuation

    result = detect_continuation(None, ["tag"], _fake_ctx_with_index())
    assert result["state"] == "new"
    assert result["continuation_of"] is None


def test_my1_detect_continuation_signature_accepts_none():
    from mnemostroma.observer.continuation_detector import detect_continuation

    hint = inspect.signature(detect_continuation).parameters["current_embedding"].annotation
    assert "None" in str(hint)


# MY-2: gateway server must neutralise capture_signals (no install_signal_handlers)
@pytest.mark.asyncio
async def test_my2_gateway_server_patches_capture_signals():
    from mnemostroma.gateway import server as srv_mod
    from mnemostroma.gateway.config import GatewayConfig

    captured = {}

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.started = True
            captured["server"] = self

        async def startup(self, sockets=None):
            pass

        async def serve(self):
            await asyncio.sleep(10)

    cfg = GatewayConfig(enabled=True, providers={})
    gs = srv_mod.GatewayServer(cfg, ctx=MagicMock(), proxy=MagicMock(), db=MagicMock())
    # Avoid real outbox worker loops.
    gs._outbox_worker_loop = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]
    orig_worker = srv_mod.GatewayServer._outbox_worker_loop
    orig_cleanup = srv_mod.GatewayServer._outbox_cleanup_loop

    async def _idle(self):
        await asyncio.sleep(10)

    with patch.object(srv_mod.uvicorn, "Server", FakeServer), \
         patch.object(srv_mod.GatewayOutbox, "__init__", lambda self, *a, **k: None), \
         patch.object(srv_mod.UpstreamRouter, "__init__", lambda self, *a, **k: None), \
         patch.object(srv_mod.GatewayServer, "_outbox_worker_loop", _idle), \
         patch.object(srv_mod.GatewayServer, "_outbox_cleanup_loop", _idle):
        await gs.start()
        try:
            server = captured["server"]
            assert "capture_signals" in server.__dict__, "capture_signals not patched"
            with server.capture_signals():
                pass  # no-op context manager yields without installing handlers
            src = Path(srv_mod.__file__).read_text(encoding="utf-8")
            assert "self._server.install_signal_handlers" not in src
        finally:
            for t in (gs._server_task, gs._outbox_worker_task, gs._outbox_cleanup_task):
                if t and not t.done():
                    t.cancel()
            await asyncio.gather(
                *[t for t in (gs._server_task, gs._outbox_worker_task, gs._outbox_cleanup_task) if t],
                return_exceptions=True,
            )


def test_my2_sse_adapter_has_no_dead_config_assignment():
    from mnemostroma.integration import mcp_sse_adapter

    src = Path(mcp_sse_adapter.__file__).read_text(encoding="utf-8")
    assert ".install_signal_handlers =" not in src
    assert "capture_signals" in src  # the real patch remains


# MY-3: executor port is the str port, distinct from the request port
def test_my3_executor_annotated_with_text_port():
    from mnemostroma.gateway.execution import GatewayExecutor
    from mnemostroma.gateway.memory_injector import (
        RequestMemoryInjector,
        TextMemoryInjector,
    )

    hint = inspect.signature(GatewayExecutor.__init__).parameters["memory_injector"].annotation
    assert "TextMemoryInjector" in str(hint)
    text_sig = inspect.signature(TextMemoryInjector.inject)
    req_sig = inspect.signature(RequestMemoryInjector.inject)
    text_param = list(text_sig.parameters.values())[1]
    req_param = list(req_sig.parameters.values())[1]
    assert text_param.annotation is str or str(text_param.annotation) == "str"
    assert "GatewayRequest" in str(req_param.annotation)
    assert TextMemoryInjector is not RequestMemoryInjector


def test_my3_production_adapter_satisfies_text_port_only():
    from mnemostroma.integration.gateway_memory import ConductorProxyMemoryInjector

    assert isinstance(ConductorProxyMemoryInjector(MagicMock()), object)
    sig = inspect.signature(ConductorProxyMemoryInjector.inject)
    params = list(sig.parameters.values())
    assert str(params[1].annotation) in ("str", "<class 'str'>") or params[1].annotation is str


# MY-4: registry fails fast with clear error; search tolerates missing manifest
def _registry_with_manifest(manifest):
    from mnemostroma.core import ModelRegistry

    cfg = SimpleNamespace(
        manifest=manifest,
        resources=SimpleNamespace(onnx_inter_threads=1, onnx_intra_threads=1),
    )
    return ModelRegistry(config=cfg)


def test_my4_registry_missing_manifest_clear_error():
    reg = _registry_with_manifest(None)
    with pytest.raises(RuntimeError, match="manifest.*missing|models manifest"):
        _ = reg.embedder


def test_my4_registry_missing_tokenizer_clear_error():
    from mnemostroma.config import ModelDefinition, ModelManifest

    manifest = ModelManifest(active_models={
        "ner": ModelDefinition(path="ner.onnx", tokenizer_path=None),
    })
    reg = _registry_with_manifest(manifest)
    with pytest.raises(RuntimeError, match="ner.*tokenizer_path"):
        _ = reg.ner


@pytest.mark.asyncio
async def test_my4_search_without_manifest_does_not_crash():
    from mnemostroma.memory.search import semantic_search

    index = MagicMock()
    index.get_current_count.return_value = 1
    index.knn_query.return_value = ([], [])
    embedder = MagicMock()
    embedder.aencode = AsyncMock(return_value=np.zeros(8, dtype=np.float32))
    ctx = SimpleNamespace(
        session_index=index,
        models=SimpleNamespace(embedder=embedder, reranker=None),
        config=SimpleNamespace(manifest=None),
        index_lock=asyncio.Lock(),
        ram_index={},
        id_to_sid={},
        persistence=None,
        current_intent_vector=None,
    )
    result = await semantic_search("q", ctx)
    assert result == []


# MY-5: dead ctx.db fallback removed (parasitic branch)
def test_my5_dead_db_fallback_removed():
    from mnemostroma import conductor

    src = Path(conductor.__file__).read_text(encoding="utf-8")
    assert "ctx.db.get_all_chunk_vectors" not in src
    assert "get_all_chunk_vectors" in src  # persistence branch kept
