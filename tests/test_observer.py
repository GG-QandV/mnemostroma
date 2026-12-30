# SPDX-License-Identifier: FSL-1.1-MIT
import pytest
import asyncio
import time
from datetime import datetime, timedelta
import numpy as np
from mnemostroma.observer.filter import deterministic_filter, detect_urgency, detect_principle
from mnemostroma.observer.utils import compress_text, is_quality_brief
from mnemostroma.memory.scoring import calculate_score

def test_deterministic_filter():
    # 1. Critical
    res = deterministic_filter("We decided to use SQLite WAL.")
    assert res["importance"] == "critical"
    assert res["needs_ner"] is True # No precision items yet
    
    # 2. Principle
    res = deterministic_filter("Always remember: we never use torch.")
    assert res["importance"] == "principle"
    
    # 3. Precision
    res = deterministic_filter("Project site: https://mnemostroma.ai")
    # Matches both 'link' and 'path' patterns
    assert len(res["precision_items"]) == 2
    types = {i["type"] for i in res["precision_items"]}
    assert "link" in types
    assert "path" in types

    # 4. Urgency
    res = deterministic_filter("Need to do this tomorrow.")
    assert res["urgency"] == "deadline_d"

def test_detect_urgency():
    day = datetime.now() + timedelta(days=5)
    level, ts = detect_urgency(f"Deadline {day:%Y-%m-%d}")
    assert level == "deadline_d"
    assert isinstance(ts, int)
    
    level, ts = detect_urgency("asap")
    assert level == "deadline_h"
    assert isinstance(ts, int)
    
    level, ts = detect_urgency("Urgent, within an hour!")
    assert level == "deadline_h"
    assert isinstance(ts, int)


@pytest.mark.parametrize("form", ["%Y-%m-%d", "%d.%m.%Y", "%d/%m/%y", "%d.%m", "%b %d", "%B %d, %Y", "%Y-%m-%d 18:00", "%Y-%m-%dT18:00"])
def test_explicit_date_is_the_deadline_itself(form):
    day = datetime.now() + timedelta(days=9)
    level, ts = detect_urgency(f"Сдать до {day.strftime(form)}, не позже")
    assert level == "deadline_d"
    assert datetime.fromtimestamp(ts).date() == day.date()


def test_past_date_does_not_hide_the_next_one():
    past, future = (datetime.now() + timedelta(days=d) for d in (-3, 4))
    _, ts = detect_urgency(f"Начали {past:%d.%m.%Y}, сдать {future:%d.%m.%Y}")
    assert datetime.fromtimestamp(ts).date() == future.date()


def test_numbers_and_past_dates_are_no_deadline():
    now = datetime.now()
    past, far, soon = (now + timedelta(days=d) for d in (-3, 150, 2))
    month = soon.strftime("%b").lower()
    for text in (
        f"сделано {past:%Y-%m-%d}", f"сделано {past:%d.%m}", f"отчёт за {far:%d.%m}",
        "ratio 3.5", "tests 1/2", "45.80 euro", "v2.6.14", "10.12.30.1", "path/10.12/x",
        f"{now:%Y-%m-%d} 05:36 INFO started", f"{now:%Y-%m-%d}T05:36:00Z", f"запись {now:%d.%m.%Y}",
        f"backup-{soon:%Y-%m-%d}.db", f"{month}ision {soon.day}", f"до {far:%Y-%m-%d}",
        f"{soon:%b %d} {now.year - 2}",
    ):
        assert detect_urgency(text) == ("none", None), text


def test_compress_text():
    text = "Ivan Kovalenko chose PostgreSQL. This is the second sentence."
    entities = [
        {"type": "person", "value": "Ivan Kovalenko", "score": 0.99},
        {"type": "technology", "value": "PostgreSQL", "score": 0.95},
        {"type": "technology", "value": "postgresql", "score": 0.80}, # Duplicate
        {"type": "organization", "value": "Yandex", "score": 0.45}, # Under threshold
    ]
    brief, tags = compress_text(text, entities)
    
    # 1. Brief logic
    assert brief == "Ivan Kovalenko chose PostgreSQL"
    
    # 2. Tags: prefix, deduplication, threshold
    assert "per:Ivan Kovalenko" in tags
    assert "tech:PostgreSQL" in tags
    assert "tech:postgresql" not in tags # Deduplicated
    assert "org:Yandex" not in tags # Low score
    assert len(tags) == 2

def test_compress_text_json_and_decimals_no_garbage():
    # ТЗ: naive split('.', 1) рвал JSON и десятичные дроби → мусорные обрывки
    text = '{"model": "gpt-4", "score": 0.95, "items": [1.5, 2.75]}. Решили использовать ONNX INT8.'
    brief, _ = compress_text(text)
    assert brief.startswith("{")
    assert "0.95" in brief
    assert "2.75" in brief
    assert brief.endswith("}")

def test_compress_text_never_cuts_mid_word():
    text = ("Очень длинное предложение которое содержит много технического "
            "контекста о том как устроена память агента ") * 6
    brief, _ = compress_text(text)
    assert len(brief) <= 120
    # Обрезка только по границе слова — последний символ буква, не пробел
    assert brief[-1].isalpha()

def test_compress_text_short_fragment_extended_with_next_sentence():
    text = "Решение принято. Переходим на SQLite WAL для персистентности."
    brief, _ = compress_text(text)
    # Короткая первая фраза дополняется следующей до связного brief
    assert len(brief) >= 20
    assert "Решение принято" in brief
    assert "SQLite WAL" in brief

def test_is_quality_brief():
    # Мусорные обрывки (примеры из ТЗ) — отсекаются
    assert not is_quality_brief("")
    assert not is_quality_brief("сс пор завер")
    assert not is_quality_brief("ещё SIG ( ж аронер")
    assert not is_quality_brief("наятина")
    assert not is_quality_brief("###!!!!")
    # Связные briefs — проходят
    assert is_quality_brief("Решили использовать PostgreSQL вместо MongoDB")
    assert is_quality_brief("Подтверждено: все 8 незакоммиченных файлов в polygon")

@pytest.mark.asyncio
async def test_calculate_score(mocker):
    # Mocking SystemContext for score calculation
    ctx = mocker.Mock()
    ctx.config.score.temporal_decay_lambda = 0.05
    ctx.config.score.weight_relevance = 0.5
    ctx.config.score.weight_temporal = 0.3
    ctx.config.score.weight_importance = 0.2
    ctx.config.importance.weight_critical = 1.0
    
    score = await calculate_score(relevance=1.0, created_at=int(time.time()), importance="critical", ctx=ctx)
    # Score should be near 0.5*1.0 + 0.3*1.0 + 0.2*1.0 = 1.0
    assert 0.9 < score <= 1.0
