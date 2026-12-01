"""LIKE candidate limits must apply after trusted visibility conditions."""

import pytest

from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.models.tables import MemoryItem
from lantai.retrieval.hybrid import RetrievalParams, hybrid_search
from lantai.storage.fts import search_fts, search_fts_bm25


@pytest.fixture
def one_like_candidate(param_env, monkeypatch):
    """Use real intent/SQL paths with a single configured candidate slot."""
    import lantai.retrieval.intent as intent_module

    session_factory, _ = param_env
    with monkeypatch.context() as patch:
        patch.setattr(settings, "DEFAULT_INTENT", "fact_lookup")
        patch.setattr(settings, "INTENT_CANDIDATE_SIZES", {"fact_lookup": 1})
        patch.setattr(intent_module, "chat_json", lambda *_a, **_kw: {"intent": "fact_lookup"})
        yield (
            session_factory,
            RetrievalParams(
                fts_recall_top_k=1,
                reranker_multiplier=1,
                reranker_enabled=False,
                supersedes_enabled=False,
            ),
        )


def _row(memory_id, *, agent_id=None, federation_id=None, shared_scope="private", **kwargs):
    return MemoryItem(
        id=memory_id,
        content="AI protocol receipt",
        user_id=kwargs.pop("user_id", "user-a"),
        tenant_id=kwargs.pop("tenant_id", "tenant-a"),
        agent_id=agent_id,
        federation_id=federation_id,
        shared_scope=shared_scope,
        lane="rule",
        decay_score=1.0,
        **kwargs,
    )


def _like_ids(session, principal, params):
    # Do not populate FTS: both real index queries must be empty, so only LIKE
    # can recall the stored rows. The short token also exercises its real branch.
    connection = session.connection().connection.driver_connection
    assert search_fts(connection, "AI", top_k=1, principal=principal) == []
    assert search_fts_bm25(connection, "AI", top_k=1, principal=principal) == []
    results = hybrid_search(
        "AI",
        top_k=1,
        session=session,
        principal=principal,
        params=params,
        use_rerank=False,
        enable_shiyi=False,
    )
    return [result["memory"]["id"] for result in results]


@pytest.mark.parametrize("hidden_kind", ["foreign-federation", "peer-agent-private"])
@pytest.mark.parametrize("visible_kind", ["legacy-null-federation", "same-federation-shared"])
def test_like_limit_does_not_starve_visible_memory(one_like_candidate, hidden_kind, visible_kind):
    session_factory, params = one_like_candidate
    principal = Principal(
        user_id="user-a", tenant_id="tenant-a", agent_id="agent-a", federation_id="fed-a"
    )
    hidden = _row(
        "a-hidden",
        agent_id="agent-b",
        federation_id="fed-b" if hidden_kind == "foreign-federation" else "fed-a",
        shared_scope="swarm_shared" if hidden_kind == "foreign-federation" else "private",
    )
    visible = (
        _row(
            "z-visible",
            user_id=None,
            tenant_id=None,
            shared_scope="swarm_shared",
        )
        if visible_kind == "legacy-null-federation"
        else _row(
            "z-visible",
            agent_id="agent-b",
            federation_id="fed-a",
            shared_scope="swarm_shared",
        )
    )
    with session_factory() as session:
        session.add_all([hidden, visible])
        session.commit()
        assert _like_ids(session, principal, params) == ["z-visible"]


def test_like_unbound_principal_preserves_legacy_recall(one_like_candidate):
    session_factory, params = one_like_candidate
    principal = Principal(user_id="user-a", tenant_id="tenant-a", agent_id="agent-a")
    with session_factory() as session:
        session.add_all(
            [
                _row("a-hidden", agent_id="agent-a", federation_id="fed-a"),
                _row("z-visible", shared_scope="swarm_shared"),
            ]
        )
        session.commit()
        assert _like_ids(session, principal, params) == ["z-visible"]
