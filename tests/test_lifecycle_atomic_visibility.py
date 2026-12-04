"""Lifecycle visibility baselines through the real atomic-fact query boundary."""

from datetime import UTC, datetime, timedelta

import pytest

from lantai.cognition.lifecycle import KnowledgeLifecycleManager
from lantai.core.acl import Principal
from lantai.core.time import iso_utc
from lantai.models.tables import FactAtomic, FactEntity, MemoryItem
from lantai.retrieval.wanbi_retriever import search_atomic_facts_by_query

AT = datetime(2026, 10, 15, tzinfo=UTC)
PRINCIPAL = Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a")


def _pair(session, name, *, source=None, fact=None):
    source_values = {
        "id": name,
        "content": "lifecycleprobe source " + name,
        "user_id": "owner",
        "tenant_id": "tenant",
        "agent_id": "agent-a",
        "valid_from": AT - timedelta(days=30),
        "created_at": AT - timedelta(days=30),
    }
    source_values.update(source or {})
    fact_values = {
        "id": "fact-" + name,
        "statement": "lifecycleprobe statement " + name,
        "predicate": "preference",
        "confidence": 0.9,
        "user_id": "owner",
        "tenant_id": "tenant",
        "agent_id": "agent-a",
        "source_memory_id": name,
        "created_at": AT - timedelta(days=30),
    }
    fact_values.update(fact or {})
    session.add_all(
        [
            MemoryItem(**source_values),
            FactAtomic(**fact_values),
            FactEntity(fact_id="fact-" + name, entity_name="lifecycleprobe", role="subject"),
        ]
    )


@pytest.mark.parametrize("status", ["active", "superseded"])
@pytest.mark.parametrize("valid_to", [AT - timedelta(days=1), AT])
def test_current_atomic_facts_exclude_expired_source(param_env, monkeypatch, status, valid_to):
    monkeypatch.setattr("lantai.retrieval.wanbi_retriever.utcnow", lambda: AT)
    sf, _ = param_env
    with sf() as session:
        _pair(session, "control")
        _pair(session, "stale", source={"lifecycle_status": status, "valid_to": valid_to})
        session.commit()
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL)
    assert {item["id"] for item in results} == {"fact-control"}


@pytest.mark.parametrize("view", ["current", "as_of", "window", "recorded"])
def test_atomic_facts_keep_valid_superseded_source_as_marked_evidence(param_env, monkeypatch, view):
    monkeypatch.setattr("lantai.retrieval.wanbi_retriever.utcnow", lambda: AT)
    sf, _ = param_env
    with sf() as session:
        _pair(session, "control")
        _pair(
            session,
            "old",
            source={
                "lifecycle_status": "superseded",
                "superseded_by": "control",
                "valid_to": AT + timedelta(days=1),
                "version": 7,
            },
        )
        session.commit()
        temporal = {}
        if view == "as_of":
            temporal = {"as_of": AT}
        elif view == "window":
            temporal = {"time_from": AT, "time_to": AT + timedelta(days=1)}
        elif view == "recorded":
            temporal = {"as_of_recorded": AT}
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL, **temporal)
    by_id = {item["id"]: item for item in results}
    assert set(by_id) == {"fact-control", "fact-old"}
    assert by_id["fact-control"]["source_version"] == 1
    assert by_id["fact-control"]["source_lifecycle_status"] == "active"
    assert by_id["fact-control"]["visibility"] == {
        "view": view,
        "is_current": True,
        "non_current_reasons": [],
    }
    assert by_id["fact-old"]["source_version"] == 7
    assert by_id["fact-old"]["source_lifecycle_status"] == "superseded"
    assert by_id["fact-old"]["visibility"] == {
        "view": view,
        "is_current": False,
        "non_current_reasons": ["superseded"],
    }


@pytest.mark.parametrize("expired_owner", ["source", "fact"])
def test_historical_atomic_facts_mark_current_expiry(param_env, monkeypatch, expired_owner):
    monkeypatch.setattr("lantai.retrieval.wanbi_retriever.utcnow", lambda: AT + timedelta(days=2))
    sf, _ = param_env
    with sf() as session:
        expires_at = AT + timedelta(days=1)
        expires = {"valid_to": iso_utc(expires_at) if expired_owner == "fact" else expires_at}
        _pair(session, "old", **{expired_owner: expires})
        session.commit()
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL, as_of=AT)
    assert [item["id"] for item in results] == ["fact-old"]
    assert results[0]["visibility"] == {
        "view": "as_of",
        "is_current": False,
        "non_current_reasons": ["expired"],
    }


@pytest.mark.parametrize("view", ["current", "as_of", "window", "recorded"])
def test_atomic_facts_cannot_revive_retired_source_in_any_view(param_env, view):
    sf, _ = param_env
    with sf() as session:
        _pair(session, "control")
        _pair(session, "retired", source={"lifecycle_status": "weakened"})
        session.flush()
        KnowledgeLifecycleManager(session).retire(session.get(MemoryItem, "retired"))
        session.commit()
        temporal = {}
        if view == "as_of":
            temporal = {"as_of": AT}
        elif view == "window":
            temporal = {"time_from": AT, "time_to": AT + timedelta(days=1)}
        elif view == "recorded":
            temporal = {"as_of_recorded": AT}
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL, **temporal)
    assert {item["id"] for item in results} == {"fact-control"}


@pytest.mark.parametrize(
    "source",
    [
        {"agent_id": "agent-b"},
        {"federation_id": "foreign"},
        {"federation_id": "fed", "tenant_id": None},
        {"federation_id": "fed", "user_id": None},
    ],
)
def test_atomic_facts_inherit_complete_source_identity(param_env, source):
    sf, _ = param_env
    viewer = Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a", federation_id="fed")
    with sf() as session:
        _pair(session, "control")
        _pair(session, "forbidden", source=source)
        _pair(session, "shared", source={"agent_id": "agent-b", "shared_scope": "swarm_shared"})
        _pair(session, "legacy", source={"agent_id": None, "user_id": None, "tenant_id": None})
        session.commit()
        results = search_atomic_facts_by_query(session, "lifecycleprobe", viewer, limit=20)
    assert {item["id"] for item in results} == {"fact-control", "fact-shared", "fact-legacy"}


def test_sourced_atomic_facts_keep_their_own_agent_scope(param_env):
    sf, _ = param_env
    shared_source = {"agent_id": "agent-b", "shared_scope": "swarm_shared"}
    with sf() as session:
        _pair(session, "control")
        _pair(session, "foreign-fact", fact={"agent_id": "agent-b"})
        _pair(session, "shared-caller-fact", source=shared_source)
        _pair(
            session,
            "shared-unattributed-fact",
            source=shared_source,
            fact={"agent_id": None},
        )
        session.commit()
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL, limit=20)
    assert {item["id"] for item in results} == {
        "fact-control",
        "fact-shared-caller-fact",
        "fact-shared-unattributed-fact",
    }


def test_sourceless_atomic_facts_preserve_agent_isolation(param_env):
    sf, _ = param_env
    with sf() as session:
        _pair(session, "control")
        session.add(
            FactAtomic(
                id="foreign-sourceless",
                statement="lifecycleprobe private fact",
                predicate="preference",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-b",
                confidence=0.9,
            )
        )
        session.commit()
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL)
    assert {item["id"] for item in results} == {"fact-control"}


@pytest.mark.parametrize("late_owner", ["source", "fact"])
def test_atomic_recorded_view_excludes_late_sources_and_late_extractions(param_env, late_owner):
    sf, _ = param_env
    late = {"created_at": AT + timedelta(days=1)}
    with sf() as session:
        _pair(session, "control")
        _pair(session, "late", **{late_owner: late})
        session.commit()
        results = search_atomic_facts_by_query(
            session, "lifecycleprobe", PRINCIPAL, as_of=AT, as_of_recorded=AT
        )
    assert {item["id"] for item in results} == {"fact-control"}


def test_atomic_window_uses_requested_interval_instead_of_current_time(param_env):
    sf, _ = param_env
    with sf() as session:
        _pair(
            session,
            "old",
            source={"valid_to": AT + timedelta(days=1), "lifecycle_status": "superseded"},
            fact={"valid_to": iso_utc(AT + timedelta(days=1))},
        )
        _pair(
            session,
            "successor",
            source={"valid_from": AT + timedelta(days=2)},
            fact={"valid_from": iso_utc(AT + timedelta(days=2))},
        )
        session.commit()
        results = search_atomic_facts_by_query(
            session,
            "lifecycleprobe",
            PRINCIPAL,
            time_from=AT,
            time_to=AT + timedelta(days=1),
        )
    assert {item["id"] for item in results} == {"fact-old"}


@pytest.mark.parametrize("status", ["retracted", "archived"])
def test_atomic_historical_view_does_not_revive_withdrawn_sources(param_env, status):
    sf, _ = param_env
    with sf() as session:
        _pair(session, "control")
        _pair(session, "forbidden", source={"status": status})
        session.commit()
        results = search_atomic_facts_by_query(session, "lifecycleprobe", PRINCIPAL, as_of=AT)
    assert {item["id"] for item in results} == {"fact-control"}


def test_historical_hybrid_attachment_cannot_copy_future_successor_facts(param_env):
    from lantai.retrieval.hybrid import RetrievalParams, hybrid_search
    from lantai.storage.fts import sync_fts

    sf, _ = param_env
    with sf() as session:
        _pair(
            session,
            "old",
            source={
                "lifecycle_status": "superseded",
                "superseded_by": "successor",
                "valid_to": AT + timedelta(days=1),
            },
        )
        _pair(
            session,
            "successor",
            source={"content": "successor only", "valid_from": AT + timedelta(days=1)},
        )
        session.commit()
        sync_fts(session, "old", "lifecycleprobe source old")
        session.commit()
        results = hybrid_search(
            "lifecycleprobe",
            session=session,
            principal=PRINCIPAL,
            as_of=AT,
            use_rerank=False,
            params=RetrievalParams(
                temporal_asof_strict=True,
                echo_suppress_enabled=False,
                hierarchical_layer="all",
            ),
        )
    assert [item["memory"]["id"] for item in results] == ["old"]
    assert {fact["id"] for fact in results[0]["atomic_facts"]} == {"fact-old"}


@pytest.mark.parametrize("fact_start", [AT + timedelta(days=1), AT + timedelta(days=10)])
def test_atomic_window_requires_fact_and_source_to_be_valid_together(param_env, fact_start):
    sf, _ = param_env
    with sf() as session:
        _pair(session, "control")
        _pair(
            session,
            "disjoint",
            source={"valid_to": AT + timedelta(days=1)},
            fact={"valid_from": iso_utc(fact_start)},
        )
        session.commit()
        results = search_atomic_facts_by_query(
            session,
            "lifecycleprobe",
            PRINCIPAL,
            time_from=AT,
            time_to=AT + timedelta(days=30),
        )
    assert {item["id"] for item in results} == {"fact-control"}
