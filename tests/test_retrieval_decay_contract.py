"""Persisted decay classes must govern real retrieval scores and explanations."""

from datetime import UTC, datetime, timedelta

import pytest

from lantai.core import time as time_module
from lantai.core.ids import new_id
from lantai.models.tables import CognitiveRole, MemoryItem
from lantai.retrieval import hybrid
from lantai.services.memory_service import set_decay_class
from lantai.storage.fts import sync_fts

FIXED_NOW = datetime(2026, 11, 1, tzinfo=UTC)
QUERY = "contractprobe"


@pytest.fixture(params=["vector", "keyword"])
def retrieval_env(request, param_env):
    session_factory, _ = param_env
    memory_ids = []

    class VectorStore:
        def search(self, *args, **kwargs):
            if request.param == "keyword":
                return []
            return [{"id": mid, "distance": 0.1} for mid in memory_ids]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(time_module, "utcnow", lambda: FIXED_NOW)
        mp.setattr(hybrid, "get_vector_store", VectorStore)
        yield session_factory, memory_ids


def _seed(session_factory, **overrides):
    mid = new_id("mem")
    values = {
        "id": mid,
        "key": mid,
        "content": f"{QUERY} memory",
        "memory_type": "general",
        "lane": "general",
        "status": "active",
        "role": CognitiveRole.OBSERVATION,
        "decay_class": "episodic",
        "decay_score": 1.0,
        "created_at": FIXED_NOW - timedelta(days=180),
        "last_used_at": FIXED_NOW - timedelta(days=180),
        "valid_from": None,
        "valid_to": None,
    }
    with session_factory() as session:
        memory = MemoryItem(**{**values, **overrides})
        session.add(memory)
        session.commit()
        sync_fts(session, mid, memory.content)
        session.commit()
    return mid


def _params(**overrides):
    return hybrid.RetrievalParams(
        **{
            "w_vector": 0.0,
            "w_bm25": 0.0,
            "w_fts": 0.0,
            "w_decay": 1.0,
            "reranker_enabled": False,
            "supersedes_enabled": False,
            "echo_suppress_enabled": False,
            "mmr_enabled": False,
            "errsig_bonus": 0.0,
            "episode_credit_enabled": False,
            "hierarchical_layer": "all",
            **overrides,
        }
    )


def test_set_decay_class_changes_retrieval_score_and_explain(retrieval_env):
    session_factory, memory_ids = retrieval_env
    mid = _seed(session_factory)
    memory_ids.append(mid)

    for decay_class, expected in [
        ("episodic", 0.015625),
        ("procedural", 1.0),
        ("semantic", 0.5),
    ]:
        assert set_decay_class(mid, decay_class)["ok"] is True
        with session_factory() as session:
            results = hybrid.hybrid_search(
                QUERY,
                session=session,
                params=_params(),
                use_rerank=False,
                explain=True,
            )

        assert len(results) == 1
        result = results[0]
        assert result["memory"]["id"] == mid
        assert result["memory"]["role"] == "observation"
        assert result["memory"]["decay_class"] == decay_class
        assert result["score"] == pytest.approx(expected)
        assert result["explain"]["decay_class"] == decay_class
        assert result["explain"]["decay_multiplier"] == round(expected, 4)
        assert result["explain"]["decay"] == round(expected, 4)
        assert result["explain"]["lane_boost"] == 1.0


@pytest.mark.parametrize(
    ("role", "decay_class", "expected_class", "expected_multiplier", "boost"),
    [
        (CognitiveRole.RULE, "episodic", "episodic", 0.015625, 1.3),
        (CognitiveRole.OBSERVATION, "semantic", "semantic", 0.5, 1.0),
        (CognitiveRole.BELIEF, "", "semantic", 0.5, 1.2),
        (CognitiveRole.RULE, "", "procedural", 1.0, 1.3),
        (CognitiveRole.OBSERVATION, "", "episodic", 0.015625, 1.0),
    ],
)
def test_explicit_decay_and_role_fallback_keep_role_boost(
    retrieval_env, role, decay_class, expected_class, expected_multiplier, boost
):
    session_factory, memory_ids = retrieval_env
    mid = _seed(session_factory, role=role, decay_class=decay_class)
    memory_ids.append(mid)

    with session_factory() as session:
        results = hybrid.hybrid_search(
            QUERY, session=session, params=_params(), use_rerank=False, explain=True
        )

    assert len(results) == 1
    result = results[0]
    assert result["memory"]["id"] == mid
    assert result["score"] == pytest.approx(expected_multiplier * boost)
    assert result["explain"]["decay_class"] == expected_class
    assert result["explain"]["decay_multiplier"] == round(expected_multiplier, 4)
    assert result["explain"]["lane_boost"] == boost


@pytest.mark.parametrize(
    ("miss_fields", "expected_score"),
    [
        ({"valid_from": FIXED_NOW + timedelta(days=1)}, 0.8),
        # Chronos' existing expiry penalty composes with the temporal soft penalty.
        ({"valid_to": FIXED_NOW - timedelta(days=1)}, 0.24),
        ({"event_time": FIXED_NOW - timedelta(days=30), "event_time_precision": "day"}, 0.8),
    ],
    ids=["future", "expired", "event_miss"],
)
def test_soft_historical_miss_reduces_score_without_persisting(
    retrieval_env, miss_fields, expected_score
):
    session_factory, memory_ids = retrieval_env
    missed_id = _seed(session_factory, decay_class="procedural", **miss_fields)
    matched_id = _seed(
        session_factory,
        decay_class="procedural",
        valid_from=FIXED_NOW - timedelta(days=1),
        valid_to=FIXED_NOW + timedelta(days=1),
    )
    memory_ids.extend([missed_id, matched_id])

    with session_factory() as session:
        results = hybrid.hybrid_search(
            QUERY,
            session=session,
            as_of=FIXED_NOW,
            params=_params(temporal_asof_strict=False, temporal_fuzzy_penalty=0.8),
            use_rerank=False,
            explain=True,
        )
        session.commit()

    by_id = {result["memory"]["id"]: result for result in results}
    assert set(by_id) == {missed_id, matched_id}
    assert by_id[matched_id]["score"] == pytest.approx(1.0)
    assert by_id[missed_id]["score"] == pytest.approx(expected_score)
    assert by_id[missed_id]["explain"]["decay"] == pytest.approx(expected_score)
    assert by_id[missed_id]["memory"]["decay_score"] == pytest.approx(expected_score)
    with session_factory() as session:
        assert session.get(MemoryItem, missed_id).decay_score == 1.0
