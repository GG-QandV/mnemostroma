# SPDX-License-Identifier: FSL-1.1-MIT
import pytest
import numpy as np
import time
from types import SimpleNamespace
from typing import Dict, Any

from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.tuner.conflict import check_conflict, decisions_contradict

# A mock Context to satisfy SystemContext typing for check_conflict
class MockMatrixSearch:
    def __init__(self):
        self.vectors = []
        self.labels = []
        
    def add_items(self, items, labels):
        self.vectors.extend(items)
        self.labels.extend(labels)
        
    def get_current_count(self):
        return len(self.vectors)
        
    def knn_query(self, query, k=10):
        if not self.vectors:
            return [], []
            
        distances = []
        for v in self.vectors:
            # Handle both 1D and 2D queries (reshape handling as mock)
            vec = query[0] if query.ndim > 1 else query
            dist = 1.0 - float(np.dot(vec, v) / (np.linalg.norm(vec) * np.linalg.norm(v)))
            distances.append(dist)
            
        # Simulating returning all sorted
        sorted_indices = np.argsort(distances)[:k]
        sorted_labels = [self.labels[i] for i in sorted_indices]
        sorted_dists = [distances[i] for i in sorted_indices]
        
        return sorted_labels, sorted_dists

class MockContext:
    def __init__(self):
        self.ram_index = {}
        self.session_index = MockMatrixSearch()
        self.id_to_sid = {}
        self.sid_to_id = {}
        self.models = SimpleNamespace(embedder=_Alike(0.935))
        # check_conflict reads config.tuner.conflict_min_age_sec (time-proximity gate,
        # faec6a0): sessions closer in time than this are the same dialog, not a conflict.
        self.config = SimpleNamespace(tuner=SimpleNamespace(conflict_min_age_sec=7200))

@pytest.fixture
def mock_ctx():
    return MockContext()

@pytest.fixture
def base_embedding():
    np.random.seed(42)
    return np.random.rand(512).astype(np.float16)

def _record(*decisions, tags=(), project=None, text=""):
    return SessionBrief(
        session_id="s", brief=text or "brief", content_full=text or None,
        tags=[*tags, *(f"decision:{d}" for d in decisions)], importance="important",
        score=0.5, resolution=1.0, created_at=0, project_id=project,
        embedding=np.ones(384, dtype=np.float16),
    )


class _Alike:
    """Two different texts are exactly ``similarity`` alike."""
    def __init__(self, similarity):
        self.first, self.similarity = None, similarity

    def encode(self, text):
        self.first = self.first or text
        s = self.similarity
        return np.array([1.0, 0.0] if text == self.first else [s, (1 - s * s) ** 0.5])


# Similarities measured with the shipped model on 2026-12-27.
@pytest.mark.parametrize("a, b, similarity", [
    ("порт 8764 для прокси", "порт 9100 для прокси", 0.926),
    ("хранить логи 90 дней", "хранить логи 14 дней", 0.943),
    ("релиз в пятницу", "релиз в понедельник", 0.939),
    ("писать сервис оплаты на Go", "писать сервис оплаты на Rust", 0.932),
    ("deploy on Fly", "deploy on Hetzner", 0.928),
    ("использовать PostgreSQL вместо MongoDB", "MongoDB вместо PostgreSQL", 0.981),
])
def test_a_different_conclusion_about_one_subject_is_a_contradiction(a, b, similarity):
    assert decisions_contradict(_record(a), _record(b), _Alike(similarity)) is True
    assert decisions_contradict(_record(b), _record(a), _Alike(similarity)) is True


@pytest.mark.parametrize("a, b, similarity", [
    ("порт 8764 для прокси", "порт 8764 для прокси", 1.0),               # the same
    ("PostgreSQL 16", "PostgreSQL 16 на порту 5433", 0.907),             # refined
    ("релиз в пятницу", "выпускаем релиз в пятницу вечером", 0.967),
    ("хранить логи 90 дней", "держать логи девяносто дней", 0.946),      # reworded
    ("использовать PostgreSQL для проекта", "PostgreSQL для нашего проекта", 0.956),
    ("использовать PostgreSQL", "использовать Tailwind", 0.896),         # another subject
    ("JWT для авторизации", "OAuth для входа через Google", 0.903),
    ("Redis", "Memcached", 0.95),                                        # subject unknown
    ("PostgreSQL вместо MongoDB", "PostgreSQL вместо MySQL", 0.95),      # both may hold
])
def test_what_is_not_a_contradiction(a, b, similarity):
    assert decisions_contradict(_record(a), _record(b), _Alike(similarity)) is False


def test_conversations_without_decisions_never_contradict():
    """Two different talks are about 0.85 alike for this model: 3399 of 8070 were flagged."""
    a = _record(tags=["database"], text="Какую рыбу едят цапли на пруду")
    b = _record(tags=["database"], text="Настроили туннель и проверили вход")
    assert decisions_contradict(a, b, _Alike(0.99)) is False
    assert decisions_contradict(a, _record("порт 8764"), _Alike(0.99)) is False


def test_every_decision_of_a_record_is_compared():
    a = _record("синяя кнопка", "хранить логи 90 дней")
    b = _record("тариф для команд", "хранить логи 14 дней")
    assert decisions_contradict(a, b, _Alike(0.94)) is True


def test_another_project_may_decide_otherwise():
    a, b = "порт 8764 для прокси", "порт 9100 для прокси"
    assert decisions_contradict(_record(a, project="p1"), _record(b, project="p2"), _Alike(0.93)) is False
    assert decisions_contradict(_record(a, project="p1"), _record(b, project="p1"), _Alike(0.93)) is True
    assert decisions_contradict(_record(a, project="p1"), _record(b), _Alike(0.93)) is True


async def test_flags_without_a_decision_are_dropped_when_the_database_opens(tmp_path):
    from mnemostroma.storage.sqlite import init_db
    db = await init_db(tmp_path / "t.db")
    for sid, tags in [("false", '["database"]'), ("none", None), ("true", '["decision:port 8764"]')]:
        await db.execute(
            "INSERT INTO sessions (session_id, created_at, importance, tags, brief, conflict) "
            "VALUES (?, 1, 'important', ?, 'b', 1)", (sid, tags))
    await db.commit()
    await db.close()

    db = await init_db(tmp_path / "t.db")
    rows = await db.execute_fetchall("SELECT session_id FROM sessions WHERE conflict = 1")
    await db.close()
    assert [sid for sid, in rows] == ["true"]


def test_check_conflict(mock_ctx, base_embedding, caplog):
    """Test full conflict checker scanning HNSW and RAM index."""
    # Insert existing session
    sb_old = SessionBrief(
        session_id="old_1", brief="GraphQL API selected as primary protocol", 
        tags=["api", "decision:GraphQL for the public protocol"], importance="critical", score=0.9, resolution=1.0,
        created_at=int(time.time()) - 86400,   # past the time-proximity gate
        embedding=base_embedding
    )
    
    mock_ctx.ram_index["old_1"] = sb_old
    mock_ctx.sid_to_id["old_1"] = 1
    mock_ctx.id_to_sid[1] = "old_1"
    mock_ctx.session_index.add_items([base_embedding], [1])
    
    # New session matching the topic but contradicting the decision
    sim_vec = base_embedding.copy()
    sim_vec[10] += 0.001  # extremely similar, almost identical topic
    
    sb_new = SessionBrief(
        session_id="new_1", brief="REST API selected instead of GraphQL", 
        tags=["api", "decision:REST for the public protocol"], importance="critical", score=0.9, resolution=1.0, created_at=int(time.time()),
        embedding=sim_vec
    )
    
    is_conflict = check_conflict(sb_new, mock_ctx)
    
    assert is_conflict is True
    assert sb_new.conflict_flag is True
    assert sb_old.conflict_flag is True
    assert not [r for r in caplog.records if r.levelname == "WARNING"]  # would colour the tray

def test_conflict_ignores_background(mock_ctx, base_embedding):
    """Test that background/important sessions do not trigger critical conflicts if not critical."""
    sb_old = SessionBrief(
        session_id="old_2", brief="I like GraphQL", 
        tags=["api", "decision:GraphQL for the public protocol"], importance="background", score=0.5, resolution=1.0,
        created_at=int(time.time()) - 86400,   # past the gate: importance is what must stop it here
        embedding=base_embedding
    )
    
    mock_ctx.ram_index["old_2"] = sb_old
    mock_ctx.sid_to_id["old_2"] = 2
    mock_ctx.id_to_sid[2] = "old_2"
    mock_ctx.session_index.add_items([base_embedding], [2])
    
    sim_vec = base_embedding.copy()
    sb_new = SessionBrief(
        session_id="new_2", brief="GraphQL is replaced by REST", 
        tags=["api", "decision:REST for the public protocol"], importance="critical", score=0.9, resolution=1.0, created_at=int(time.time()),
        embedding=sim_vec
    )
    
    is_conflict = check_conflict(sb_new, mock_ctx)
    
    # Because old is 'background', it shouldn't trigger critical conflict
    assert is_conflict is False
    assert sb_new.conflict_flag is False
