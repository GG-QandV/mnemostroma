# SPDX-License-Identifier: FSL-1.1-MIT
import pytest
import numpy as np
import time
from types import SimpleNamespace
from typing import Dict, Any

from mnemostroma.memory.session_index import SessionBrief
from mnemostroma.tuner.conflict import check_conflict, decisions_contradict

# A mock Context to satisfy SystemContext typing for check_conflict
class MockEmbedder:
    def encode(self, text: str) -> np.ndarray:
        # returns deterministic vectors based on string hash for simple testing
        np.random.seed(hash(text) & 0xFFFFFFFF)
        return np.random.rand(384).astype(np.float16)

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
        self.models = type('obj', (object,), {'embedder': MockEmbedder()})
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

def test_decisions_contradict():
    embedder = MockEmbedder()
    
    # Matching topics, different conclusions
    sb1 = SessionBrief(
        session_id="s1", brief="Решили использовать PostgreSQL вместо MongoDB", 
        tags=["database"], importance="critical", score=0.9, resolution=1.0, created_at=0,
        embedding=np.ones(384).astype(np.float16)
    )
    
    # Vector simulation for "highly similar topic"
    sim_vec = np.ones(384).astype(np.float16)
    sim_vec[0] = 0.999 # slight perturbation
    
    sb2 = SessionBrief(
        session_id="s2", brief="Выбрали MongoDB вместо PostgreSQL категорически", 
        tags=["database"], importance="critical", score=0.9, resolution=1.0, created_at=0,
        embedding=sim_vec
    )
    
    # Should flag as contradiction
    contradict = decisions_contradict(sb1, sb2, embedder)
    assert contradict == True
    
    # Non-conflicting (different topics altogether)
    sb3 = SessionBrief(
        session_id="s3", brief="Используем JWT для авторизации", 
        tags=["auth"], importance="critical", score=0.9, resolution=1.0, created_at=0,
        embedding=np.zeros(384).astype(np.float16)
    )
    
    contradict2 = decisions_contradict(sb1, sb3, embedder)
    assert contradict2 == False  # low cosine sim


def test_decisions_contradict_uses_content_full():
    """ТЗ: сравнение идёт по полному тексту события, а не по мусорному brief."""
    embedder = MockEmbedder()

    sim_vec = np.ones(384).astype(np.float16)
    sim_vec[0] = 0.999

    # briefs — мусорные обрывки, но content_full — осмысленные решения
    sb1 = SessionBrief(
        session_id="s1", brief="Мусор обрыв", tags=["database"],
        importance="critical", score=0.9, resolution=1.0, created_at=0,
        embedding=np.ones(384).astype(np.float16),
        content_full="Решили использовать PostgreSQL вместо MongoDB",
    )
    sb2 = SessionBrief(
        session_id="s2", brief="Другой мусор", tags=["database"],
        importance="critical", score=0.9, resolution=1.0, created_at=0,
        embedding=sim_vec,
        content_full="Выбрали MongoDB вместо PostgreSQL категорически",
    )

    # Конфликт обнаруживается, несмотря на мусорные briefs
    assert decisions_contradict(sb1, sb2, embedder) is True

    # Одинаковый вывод — не конфликт (edit-ratio по content_full близок к 1)
    sb_same = SessionBrief(
        session_id="s4", brief="Мусор", tags=["database"],
        importance="critical", score=0.9, resolution=1.0, created_at=0,
        embedding=sim_vec,
        content_full="Решили использовать PostgreSQL вместо MongoDB окончательно",
    )
    assert decisions_contradict(sb1, sb_same, embedder) is False
    

def test_check_conflict(mock_ctx, base_embedding):
    """Test full conflict checker scanning HNSW and RAM index."""
    # Insert existing session
    sb_old = SessionBrief(
        session_id="old_1", brief="GraphQL API selected as primary protocol", 
        tags=["api", "graphql"], importance="critical", score=0.9, resolution=1.0,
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
        tags=["api", "rest"], importance="critical", score=0.9, resolution=1.0, created_at=int(time.time()),
        embedding=sim_vec
    )
    
    is_conflict = check_conflict(sb_new, mock_ctx)
    
    assert is_conflict is True
    assert sb_new.conflict_flag is True
    assert sb_old.conflict_flag is True

def test_conflict_ignores_background(mock_ctx, base_embedding):
    """Test that background/important sessions do not trigger critical conflicts if not critical."""
    sb_old = SessionBrief(
        session_id="old_2", brief="I like GraphQL", 
        tags=["api", "graphql"], importance="background", score=0.5, resolution=1.0,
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
        tags=["api", "rest"], importance="critical", score=0.9, resolution=1.0, created_at=int(time.time()),
        embedding=sim_vec
    )
    
    is_conflict = check_conflict(sb_new, mock_ctx)
    
    # Because old is 'background', it shouldn't trigger critical conflict
    assert is_conflict is False
    assert sb_new.conflict_flag is False
