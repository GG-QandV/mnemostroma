# SPDX-License-Identifier: FSL-1.1-MIT
"""Tests for PROTOCOL_BLOCK injection in ConductorProxy."""
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from mnemostroma.integration.proxy import ConductorProxy
from mnemostroma.memory.session_index import SessionBrief

class _MockCtx:
    def __init__(self):
        self.ram_index = {}
        self.urgency_index = {}
        self.config = MagicMock()
        self.config.integration.pure_context = False
        self.config.experience.layer_enabled = False
        self.config.tools.enabled = True
        self.config.search.embedding_dim = 384
        self.log_writer = AsyncMock()
        self._last_injected_ids = []

def make_proxy(with_principles=False, with_decisions=False):
    ctx = _MockCtx()
    if with_principles:
        sb = SessionBrief("p1", "Principle 1: never use heavy ML frameworks", ["p"], "principle", 1.0, 1.0, int(time.time()))
        ctx.ram_index["p1"] = sb
    if with_decisions:
        sb = SessionBrief("d1", "Decision 1: PostgreSQL chosen for persistence", ["d"], "critical", 0.9, 1.0, int(time.time()))
        ctx.ram_index["d1"] = sb
    return ConductorProxy(ctx)

@pytest.mark.asyncio
async def test_protocol_block_always_injected():
    """T1: PROTOCOL_BLOCK должен быть в каждом вызове inject, без исключений."""
    proxy = make_proxy()
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        # Первый запрос
        result1 = await proxy.inject("привет")
        assert "<agent_protocol>" in result1.context
        
        # Середина сессии
        for _ in range(5):
            await proxy.inject("продолжаем работу")
        result2 = await proxy.inject("что дальше?")
        assert "<agent_protocol>" in result2.context
        
        # После очистки кэша
        proxy._static_cache = ""
        result3 = await proxy.inject("новая сессия")
        assert "<agent_protocol>" in result3.context

@pytest.mark.asyncio
async def test_protocol_block_is_first():
    """T2: PROTOCOL_BLOCK должен быть до principles и decisions в блоке."""
    proxy = make_proxy(with_principles=True, with_decisions=True)
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        result = await proxy.inject("любой запрос")
        ctx_str = result.context
        
        proto_pos = ctx_str.index("<agent_protocol>")
        principle_pos = ctx_str.index("<principles>")
        decision_pos = ctx_str.index("<decisions>")
        
        assert proto_pos < principle_pos
        assert proto_pos < decision_pos

@pytest.mark.asyncio
async def test_protocol_block_content_intact():
    """T3: Все обязательные директивы должны присутствовать дословно."""
    proxy = make_proxy()
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        result = await proxy.inject("тест")
        ctx_str = result.context
        
        assert "ctx_semantic" in ctx_str
        assert "ctx_anchors" in ctx_str
        assert "ctx_search" in ctx_str
        assert "ctx_bridge()" in ctx_str
        assert "MANDATORY" in ctx_str
        assert "FORBIDDEN" in ctx_str
        assert "Reading is not optional" in ctx_str

@pytest.mark.asyncio
async def test_protocol_block_no_duplicates():
    """T4: PROTOCOL_BLOCK не должен появляться дважды в одном инжекте."""
    proxy = make_proxy()
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        result = await proxy.inject("тест")
        ctx_str = result.context
        
        assert ctx_str.count("<agent_protocol>") == 1
        assert ctx_str.count("</agent_protocol>") == 1

@pytest.mark.asyncio
async def test_protocol_block_within_token_budget():
    """T5: Итоговый инжект с протоколом должен укладываться в 600 токенов."""
    proxy = make_proxy(with_principles=True, with_decisions=True)
    # Mock semantic with several results
    results = [SessionBrief(f"s{i}", "A"*100, ["t"], "important", 0.5, 1.0, int(time.time())) for i in range(3)]
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=results)):
        result = await proxy.inject("тест с полным контекстом")
        ctx_str = result.context
        
        # ~4 символа на токен — грубая оценка
        estimated_tokens = len(ctx_str) / 4
        assert estimated_tokens <= 600, f"Превышен бюджет: ~{estimated_tokens:.0f} токенов"

@pytest.mark.asyncio
async def test_garbage_briefs_not_injected():
    """ТЗ: мусорный brief не должен попадать в инжект (static + relevant)."""
    ctx = _MockCtx()
    good = SessionBrief("g1", "Решили использовать PostgreSQL вместо MongoDB", ["db"], "critical", 0.9, 1.0, int(time.time()))
    garbage = SessionBrief("bad1", "сс пор завер", ["x"], "critical", 0.5, 1.0, int(time.time()))
    ctx.ram_index["g1"] = good
    ctx.ram_index["bad1"] = garbage
    proxy = ConductorProxy(ctx)
    with patch("mnemostroma.integration.proxy.ctx_semantic",
               AsyncMock(return_value=[garbage, good])):
        result = await proxy.inject("тест")
        assert "сс пор завер" not in result.context
        assert "Решили использовать PostgreSQL" in result.context
        # В relevant попал только связный brief
        assert "bad1" not in result.context
        assert "g1" in result.context

@pytest.mark.asyncio
async def test_static_sections_capped_and_deduped():
    """ТЗ: `<conflicts>`/`<principles>`/`<decisions>` ограничены капом."""
    ctx = _MockCtx()
    ts = int(time.time())
    # 15 разных конфликтных critical + 15 принципов
    for i in range(15):
        ctx.ram_index[f"c{i}"] = SessionBrief(
            f"c{i}", f"Столкновение по теме номер {i} в проекте", ["c"],
            "critical", 0.5, 1.0, ts - i, conflict_flag=True,
        )
        ctx.ram_index[f"p{i}"] = SessionBrief(
            f"p{i}", f"Принцип номер {i}: запрет на тяжёлые фреймворки", ["p"],
            "principle", 1.0, 1.0, ts - i,
        )
    proxy = ConductorProxy(ctx)
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        result = await proxy.inject("тест")
        ctx_str = result.context

        def _lines(section: str) -> int:
            import re
            m = re.search(rf"<{section}>(.*?)</{section}>", ctx_str, re.S)
            return len([l for l in m.group(1).splitlines() if l.strip().startswith("- ")]) if m else 0

        assert _lines("conflicts") <= 5
        assert _lines("principles") <= 5
        assert _lines("decisions") <= 7

@pytest.mark.asyncio
async def test_last_session_skips_garbage_brief():
    """ТЗ: `<last_session>` должен быть связным, а не мусорным обрывком."""
    ctx = _MockCtx()
    ts = int(time.time())
    garbage = SessionBrief("bad", "язаупо", ["x"], "important", 0.5, 1.0, ts)
    good = SessionBrief("good", "Завершён анализ и зафиксировано решение по схеме", ["x"], "important", 0.5, 1.0, ts - 10)
    ctx.ram_index["bad"] = garbage
    ctx.ram_index["good"] = good
    proxy = ConductorProxy(ctx)
    with patch("mnemostroma.integration.proxy.ctx_semantic", AsyncMock(return_value=[])):
        result = await proxy.inject("тест")
        ctx_str = result.context
        assert "язаупо" not in ctx_str
        assert "Завершён анализ" in ctx_str
