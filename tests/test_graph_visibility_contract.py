"""Graph candidates must obey the same scope as primary search results."""

from datetime import UTC, datetime

import pytest
from sqlmodel import Session, SQLModel, create_engine

from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.models.tables import FactAtomic, FactEntity, MemoryEdge, MemoryItem
from lantai.retrieval.graph_retriever import (
    expand_graph_associations,
    graph_augmented_search,
    one_hop_neighbor_ids,
)
from lantai.storage.fts import sync_fts


@pytest.fixture
def graph_session():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _memory(session, memory_id, **overrides):
    values = {
        "id": memory_id,
        "content": f"graphproof {memory_id}",
        "key": memory_id,
        "user_id": "alice",
        "tenant_id": "team-a",
        "agent_id": "agent-a",
        "namespace": "work",
        "lane": "general",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    session.add(MemoryItem(**values))
    session.commit()


def _edge(session, edge_id, source_id, target_id, **overrides):
    values = {
        "id": edge_id,
        "source_memory_id": source_id,
        "target_memory_id": target_id,
        "relation": "supports",
        "confidence": 0.9,
        "user_id": "alice",
        "tenant_id": "team-a",
        "agent_id": "agent-a",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    session.add(MemoryEdge(**values))
    session.commit()


def _fact(session, fact_id, source_id, **overrides):
    values = {
        "id": fact_id,
        "statement": fact_id,
        "predicate": "describes",
        "confidence": 0.9,
        "source_memory_id": source_id,
        "user_id": "alice",
        "tenant_id": "team-a",
        "agent_id": "agent-a",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    session.add(FactAtomic(**values))
    session.add(FactEntity(fact_id=fact_id, entity_name="shared-entity", role="subject"))
    session.commit()


@pytest.mark.parametrize(
    "blocked",
    [
        {"user_id": "bob"},
        {"tenant_id": "team-b"},
        {"agent_id": "agent-b"},
        {"lane": "secret"},
        {"status": "archived"},
        {"status": "retracted"},
        {"valid_from": datetime(2099, 1, 1, tzinfo=UTC)},
    ],
)
def test_rejected_neighbor_cannot_bridge_or_supply_facts(graph_session, blocked):
    for memory_id in ("seed", "allowed", "far"):
        _memory(graph_session, memory_id)
    _memory(graph_session, "blocked", **blocked)
    _edge(graph_session, "allowed-edge", "seed", "allowed")
    _edge(graph_session, "blocked-edge", "seed", "blocked")
    _edge(graph_session, "bridge-edge", "blocked", "far")
    graph_session.add(
        FactAtomic(
            id="blocked-source-fact",
            statement="blocked source secret fact",
            predicate="describes",
            confidence=0.9,
            source_memory_id="blocked",
        )
    )
    graph_session.commit()

    associated = expand_graph_associations(
        ["seed"],
        session=graph_session,
        principal=Principal(
            user_id="alice", tenant_id="team-a", agent_id="agent-a", allowed_lanes=["general"]
        ),
    )

    assert {item["memory_id"] for item in associated} == {"allowed"}
    assert "blocked source secret fact" not in str(associated)


def test_namespace_and_seed_scope_are_exact(graph_session):
    for memory_id in ("seed", "allowed", "far"):
        _memory(graph_session, memory_id)
    _memory(graph_session, "blocked", namespace="other")
    _edge(graph_session, "allowed-edge", "seed", "allowed")
    _edge(graph_session, "blocked-edge", "seed", "blocked")
    _edge(graph_session, "bridge-edge", "blocked", "far")

    associated = expand_graph_associations(
        ["seed"], session=graph_session, principal=Principal(role="admin"), namespace="work"
    )

    assert {item["memory_id"] for item in associated} == {"allowed"}
    assert (
        expand_graph_associations(
            ["blocked"], session=graph_session, principal=Principal(role="admin"), namespace="work"
        )
        == []
    )


@pytest.mark.parametrize(
    "blocked_scope",
    [
        {"namespace": "other"},
        {"user_id": "bob"},
        {"tenant_id": "team-b"},
        {"agent_id": "agent-b"},
        {"lane": "secret"},
        {"status": "archived"},
        {"status": "retracted"},
        {"valid_from": datetime(2099, 1, 1, tzinfo=UTC)},
        {"created_at": datetime(2026, 7, 3, tzinfo=UTC)},
    ],
)
def test_verbatim_graph_ids_keep_scope_and_temporal_checks(graph_session, blocked_scope):
    _memory(graph_session, "allowed-seed", memory_type="verbatim")
    _memory(graph_session, "allowed-neighbor", memory_type="verbatim")
    _memory(graph_session, "blocked-seed", memory_type="verbatim", **blocked_scope)
    _memory(graph_session, "blocked-neighbor")
    _edge(graph_session, "allowed-edge", "allowed-seed", "allowed-neighbor")
    _edge(graph_session, "blocked-edge", "blocked-seed", "blocked-neighbor")

    associated = expand_graph_associations(
        ["allowed-seed", "blocked-seed"],
        session=graph_session,
        namespace="work",
        as_of_recorded="2026-07-02T00:00:00Z",
        principal=Principal(
            user_id="alice", tenant_id="team-a", agent_id="agent-a", allowed_lanes=["general"]
        ),
    )

    assert {item["memory_id"] for item in associated} == {"allowed-neighbor"}


def test_explicit_graph_memory_type_still_rejects_verbatim_seed(graph_session):
    _memory(graph_session, "verbatim-seed", memory_type="verbatim")
    _memory(graph_session, "neighbor")
    _edge(graph_session, "type-edge", "verbatim-seed", "neighbor")

    assert (
        expand_graph_associations(
            ["verbatim-seed"],
            session=graph_session,
            principal=Principal(user_id="alice"),
            memory_types=["text"],
        )
        == []
    )


@pytest.mark.parametrize("edge_scope", [{"tenant_id": "team-b"}, {"agent_id": "agent-b"}])
def test_edges_have_their_own_tenant_and_agent_scope(graph_session, edge_scope):
    for memory_id in ("seed", "allowed", "blocked", "far"):
        _memory(graph_session, memory_id)
    _edge(graph_session, "allowed-edge", "seed", "allowed")
    _edge(graph_session, "blocked-edge", "seed", "blocked", **edge_scope)
    _edge(graph_session, "bridge-edge", "blocked", "far")

    associated = expand_graph_associations(
        ["seed"],
        session=graph_session,
        principal=Principal(user_id="alice", tenant_id="team-a", agent_id="agent-a"),
    )

    assert {item["memory_id"] for item in associated} == {"allowed"}


@pytest.mark.parametrize("id_only", [False, True])
def test_recorded_view_checks_relationship_creation_time(graph_session, id_only):
    for memory_id in ("seed", "allowed", "late-edge"):
        _memory(graph_session, memory_id)
    _edge(graph_session, "allowed-edge", "seed", "allowed")
    _edge(
        graph_session,
        "later-edge",
        "seed",
        "late-edge",
        created_at=datetime(2026, 7, 2, microsecond=1, tzinfo=UTC),
    )
    retrieve = one_hop_neighbor_ids if id_only else expand_graph_associations

    associated = retrieve(
        ["seed"],
        session=graph_session,
        principal=Principal(role="admin"),
        as_of_recorded="2026-07-02T08:00:00+08:00",
    )

    assert {item["memory_id"] for item in associated} == {"allowed"}


@pytest.mark.parametrize("requested_lanes", [[], ["secret"]])
def test_empty_lane_intersection_rejects_primary_results(param_env, requested_lanes):
    session_factory, _ = param_env
    with session_factory() as session:
        _memory(session, "primary")
        sync_fts(session, "primary", "graphproof primary")
        session.commit()

        response = graph_augmented_search(
            "graphproof primary",
            session=session,
            allowed_lanes=requested_lanes,
            principal=Principal(user_id="alice", allowed_lanes=["general"]),
        )
        control = graph_augmented_search(
            "graphproof primary",
            session=session,
            allowed_lanes=["general"],
            principal=Principal(user_id="alice", allowed_lanes=["general"]),
        )

    assert response["primary_results"] == []
    assert response["associated_memories"] == []
    assert [item["memory"]["id"] for item in control["primary_results"]] == ["primary"]


@pytest.mark.parametrize("hop", [1, 2])
@pytest.mark.parametrize(
    "blocked_fact",
    [
        {"user_id": "bob"},
        {"tenant_id": "team-b"},
        {"agent_id": "agent-b"},
        {"valid_from": "2026-07-03T00:00:00Z"},
        {"valid_from": "2026-07-02T00:00:00.000001Z"},
        {"valid_to": "2026-07-02T00:00:00Z"},
        {"created_at": datetime(2026, 7, 3, tzinfo=UTC)},
    ],
)
def test_fact_expansion_checks_fact_identity_and_time(graph_session, hop, blocked_fact):
    for memory_id in ("seed", "second-source"):
        _memory(graph_session, memory_id)
    _fact(graph_session, "allowed-seed-fact", "seed")
    _fact(graph_session, "blocked-fact", "seed" if hop == 1 else "second-source", **blocked_fact)
    _fact(graph_session, "allowed-second-fact", "second-source")

    associated = expand_graph_associations(
        ["seed"],
        session=graph_session,
        namespace="work",
        as_of="2026-07-02T00:00:00Z",
        as_of_recorded="2026-07-02T00:00:00Z",
        principal=Principal(user_id="alice", tenant_id="team-a", agent_id="agent-a"),
    )

    assert {item["content"] for item in associated} == {"allowed-seed-fact", "allowed-second-fact"}


@pytest.mark.parametrize(
    "blocked_source",
    [
        {"namespace": "other"},
        {"user_id": "bob"},
        {"tenant_id": "team-b"},
        {"agent_id": "agent-b"},
        {"lane": "secret"},
        {"domain": "agent"},
        {"shared_scope": "swarm_shared"},
        {"memory_type": "verbatim"},
        {"status": "archived"},
        {"status": "retracted"},
        {"valid_from": datetime(2099, 1, 1, tzinfo=UTC)},
    ],
)
def test_second_fact_source_obeys_primary_scope(graph_session, blocked_source):
    _memory(graph_session, "seed")
    _memory(graph_session, "second-source", **blocked_source)
    _fact(graph_session, "allowed-seed-fact", "seed")
    _fact(graph_session, "blocked-source-fact", "second-source")
    _fact(graph_session, "orphan-fact", None)

    associated = expand_graph_associations(
        ["seed"],
        session=graph_session,
        namespace="work",
        domain="user",
        shared_scope="private",
        memory_types=["text"],
        allowed_lanes=["general"],
        principal=Principal(user_id="alice", tenant_id="team-a", agent_id="agent-a"),
    )

    assert {item["content"] for item in associated} == {"allowed-seed-fact"}


def test_fact_window_is_suppressed_and_memory_neighbors_remain(graph_session):
    _memory(graph_session, "seed")
    _memory(graph_session, "allowed")
    _edge(graph_session, "allowed-edge", "seed", "allowed")
    _fact(graph_session, "unprovable-window-fact", "seed")

    associated = expand_graph_associations(
        ["seed"],
        session=graph_session,
        principal=Principal(user_id="alice"),
        time_from="2026-01-01T00:00:00Z",
        time_to="2026-07-01T00:00:00Z",
    )

    assert {item["content"] for item in associated} == {"graphproof allowed"}


def test_explicit_historical_view_keeps_valid_old_value_unmarked(param_env, monkeypatch):
    monkeypatch.setattr(settings, "TEMPORAL_ASOF_STRICT", True)
    session_factory, _ = param_env
    with session_factory() as session:
        _memory(
            session,
            "old-value",
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
            valid_to=datetime(2026, 6, 1, tzinfo=UTC),
            lifecycle_status="superseded",
            superseded_by="new-value",
        )
        _memory(session, "new-value", valid_from=datetime(2026, 6, 1, tzinfo=UTC))
        for memory_id in ("old-value", "new-value"):
            sync_fts(session, memory_id, f"graphproof {memory_id}")
        session.commit()

        historical = graph_augmented_search(
            "graphproof", session=session, principal=Principal(user_id="alice"), as_of="2026-03-01"
        )
        current = graph_augmented_search(
            "graphproof", session=session, principal=Principal(user_id="alice")
        )

    assert [item["memory"]["id"] for item in historical["primary_results"]] == ["old-value"]
    assert historical["primary_results"][0]["document"] == "graphproof old-value"
    assert [item["memory"]["id"] for item in current["primary_results"]] == ["new-value"]


@pytest.mark.parametrize("namespace", ["", " ", 0, True, [], {}])
@pytest.mark.parametrize("retrieve", [expand_graph_associations, graph_augmented_search])
def test_graph_entries_reject_invalid_namespace(graph_session, namespace, retrieve):
    with pytest.raises(ValueError, match="namespace"):
        retrieve(
            "query" if retrieve is graph_augmented_search else [],
            session=graph_session,
            namespace=namespace,
        )


def test_shared_source_does_not_grant_fact_cross_agent_access(graph_session):
    _memory(graph_session, "seed", agent_id="agent-b", shared_scope="swarm_shared")
    _fact(graph_session, "own-agent-fact", "seed")
    _fact(graph_session, "other-agent-fact", "seed", agent_id="agent-b")

    associated = expand_graph_associations(
        ["seed"],
        session=graph_session,
        namespace="work",
        principal=Principal(user_id="alice", tenant_id="team-a", agent_id="agent-a"),
    )

    assert {item["content"] for item in associated} == {"own-agent-fact"}


@pytest.mark.parametrize("retrospective", [False, True])
def test_fact_lane_memories_obey_associated_supersede_guard(param_env, monkeypatch, retrospective):
    from lantai.cognition.late_correction import apply_supersede_correction

    monkeypatch.setattr(settings, "TEMPORAL_ASOF_STRICT", False)
    monkeypatch.setattr(settings, "SHELL_HOOK_SUPERSEDED_GUARD", True)
    session_factory, _ = param_env
    old_text = "obsolete graph fact memory"
    with session_factory() as session:
        _memory(
            session,
            "old-fact-memory",
            content=old_text,
            lane="fact",
            event_time=datetime(2026, 1, 1, tzinfo=UTC),
        )
        _memory(
            session,
            "new-fact-memory",
            content="newgraphseed",
            lane="fact",
            event_time=datetime(2026, 6, 1, tzinfo=UTC),
        )
        for memory_id in ("old-fact-memory", "new-fact-memory"):
            row = session.get(MemoryItem, memory_id)
            sync_fts(session, row.id, row.content)
        result = apply_supersede_correction(
            session.get(MemoryItem, "old-fact-memory"),
            session.get(MemoryItem, "new-fact-memory"),
            session=session,
        )
        session.commit()
        assert result["ok"] is True

        response = graph_augmented_search(
            "\u4ee5\u524d newgraphseed" if retrospective else "newgraphseed",
            top_k=1,
            session=session,
            principal=Principal(user_id="alice"),
        )

    assert [item["memory"]["id"] for item in response["primary_results"]] == ["new-fact-memory"]
    old_hits = [
        item for item in response["associated_memories"] if item["memory_id"] == "old-fact-memory"
    ]
    if retrospective:
        assert len(old_hits) == 1
        assert old_hits[0]["content"] != old_text
        assert old_hits[0]["content"].endswith(old_text)
    else:
        assert old_hits == []
