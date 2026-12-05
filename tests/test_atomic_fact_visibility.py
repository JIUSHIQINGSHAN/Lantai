"""Atomic facts obey their own identity and temporal visibility contract."""

from datetime import UTC, datetime

import pytest
from sqlmodel import Session, SQLModel, create_engine

from lantai.core.acl import SYSTEM_VIEWER, Principal
from lantai.models.tables import FactAtomic, MemoryItem
from lantai.retrieval import wanbi_retriever
from lantai.retrieval.wanbi_retriever import search_atomic_facts_by_query


@pytest.fixture
def fact_session():
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            MemoryItem(
                id="source",
                key="fact-source",
                content="scopeproof source",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        session.commit()
        yield session
    engine.dispose()


def _add_fact(session, fact_id, **overrides):
    values = {
        "id": fact_id,
        "statement": f"scopeproof {fact_id}",
        "predicate": "describes",
        "source_memory_id": "source",
        "user_id": "alice",
        "tenant_id": "team-a",
        "agent_id": "agent-a",
    }
    values.update(overrides)
    session.add(FactAtomic(**values))
    session.commit()


def test_query_checks_fact_identity_before_limit(fact_session):
    _add_fact(fact_session, "other-user", user_id="bob")
    _add_fact(fact_session, "other-tenant", tenant_id="team-b")
    _add_fact(fact_session, "other-agent", agent_id="agent-b")
    _add_fact(fact_session, "own-fact")
    _add_fact(fact_session, "legacy-fact", user_id=None, tenant_id=None, agent_id=None)

    facts = search_atomic_facts_by_query(
        fact_session,
        "scopeproof",
        principal=Principal(user_id="alice", tenant_id="team-a", agent_id="agent-a"),
        limit=2,
    )

    assert {fact["id"] for fact in facts} == {"own-fact", "legacy-fact"}


@pytest.mark.parametrize("as_of", [None, "2026-07-02T08:00:00+08:00"])
def test_fact_validity_is_half_open_in_utc(fact_session, monkeypatch, as_of):
    monkeypatch.setattr(wanbi_retriever, "utcnow", lambda: datetime(2026, 7, 2, tzinfo=UTC))
    _add_fact(fact_session, "future", valid_from="2026-07-03T00:00:00Z")
    _add_fact(fact_session, "ends-at-view", valid_to="2026-07-02T00:00:00Z")
    _add_fact(
        fact_session,
        "starts-at-view",
        valid_from="2026-07-02T00:00:00+00:00",
        valid_to="2026-07-03T00:00:00Z",
    )
    _add_fact(fact_session, "open-interval")

    facts = search_atomic_facts_by_query(fact_session, "scopeproof", limit=2, as_of=as_of)

    assert {fact["id"] for fact in facts} == {"starts-at-view", "open-interval"}


def test_recorded_view_checks_fact_created_at_before_limit(fact_session):
    _add_fact(fact_session, "recorded-later", created_at=datetime(2026, 7, 3, tzinfo=UTC))
    _add_fact(
        fact_session,
        "recorded-one-microsecond-later",
        created_at=datetime(2026, 7, 2, microsecond=1, tzinfo=UTC),
    )
    _add_fact(fact_session, "recorded-at-cutoff", created_at=datetime(2026, 7, 2, tzinfo=UTC))
    _add_fact(fact_session, "recorded-earlier", created_at=datetime(2026, 7, 1, tzinfo=UTC))

    facts = search_atomic_facts_by_query(
        fact_session,
        "scopeproof",
        limit=2,
        as_of="2026-03-01T00:00:00Z",
        as_of_recorded="2026-07-02T08:00:00+08:00",
    )

    assert {fact["id"] for fact in facts} == {"recorded-at-cutoff", "recorded-earlier"}


@pytest.mark.parametrize(
    "principal",
    [None, Principal(role="admin"), Principal(role="system"), Principal(user_id=SYSTEM_VIEWER)],
)
def test_explicit_privilege_and_legacy_unscoped_query_remain_compatible(fact_session, principal):
    _add_fact(fact_session, "other-user", user_id="bob")
    _add_fact(fact_session, "other-tenant", tenant_id="team-b")
    _add_fact(fact_session, "other-agent", agent_id="agent-b")

    facts = search_atomic_facts_by_query(fact_session, "scopeproof", principal=principal)

    assert {fact["id"] for fact in facts} == {"other-user", "other-tenant", "other-agent"}


def test_unbound_tenant_and_agent_do_not_add_new_limits(fact_session):
    _add_fact(fact_session, "other-user", user_id="bob")
    _add_fact(fact_session, "other-tenant", tenant_id="team-b")
    _add_fact(fact_session, "other-agent", agent_id="agent-b")

    facts = search_atomic_facts_by_query(
        fact_session, "scopeproof", principal=Principal(user_id="alice")
    )

    assert {fact["id"] for fact in facts} == {"other-tenant", "other-agent"}


def test_source_scope_applies_before_fact_limit(fact_session):
    fact_session.add(
        MemoryItem(id="other-source", key="other-source", content="scopeproof", namespace="other")
    )
    fact_session.commit()
    for index in range(6):
        _add_fact(
            fact_session,
            f"other-source-{index}",
            source_memory_id="other-source",
            confidence=0.99,
        )
    _add_fact(fact_session, "allowed-source-fact", confidence=0.5)

    facts = search_atomic_facts_by_query(
        fact_session, "scopeproof", limit=1, source_memory_ids=["source"]
    )

    assert [fact["id"] for fact in facts] == ["allowed-source-fact"]


@pytest.mark.parametrize("source_memory_ids", [[], None])
def test_empty_and_absent_source_scope_are_distinct(fact_session, source_memory_ids):
    _add_fact(fact_session, "sourced")
    _add_fact(fact_session, "no-source", source_memory_id=None)

    facts = search_atomic_facts_by_query(
        fact_session, "scopeproof", source_memory_ids=source_memory_ids
    )

    expected = set() if source_memory_ids == [] else {"sourced", "no-source"}
    assert {fact["id"] for fact in facts} == expected


@pytest.mark.parametrize("role", ["user", "admin"])
@pytest.mark.parametrize(
    ("caller_lanes", "principal_lanes", "expected"),
    [
        pytest.param(None, None, {"sourced", "no-source"}, id="unbounded"),
        pytest.param([], None, set(), id="caller-empty"),
        pytest.param(["general"], None, {"sourced"}, id="caller-general"),
        pytest.param(None, [], set(), id="principal-empty"),
        pytest.param(None, ["general"], {"sourced"}, id="principal-general"),
        pytest.param([], [], set(), id="both-empty"),
        pytest.param([], ["general"], set(), id="caller-empty-principal-general"),
        pytest.param(["general"], [], set(), id="caller-general-principal-empty"),
        pytest.param(["general"], ["general"], {"sourced"}, id="both-general"),
        pytest.param(["private"], None, set(), id="caller-private"),
        pytest.param(None, ["private"], set(), id="principal-private"),
        pytest.param(["general"], ["private"], set(), id="disjoint-lanes"),
    ],
)
def test_lane_scopes_require_proven_source_even_for_admin(
    fact_session, role, caller_lanes, principal_lanes, expected
):
    _add_fact(fact_session, "sourced")
    _add_fact(fact_session, "no-source", source_memory_id=None)

    facts = search_atomic_facts_by_query(
        fact_session,
        "scopeproof",
        principal=Principal(
            user_id="alice",
            tenant_id="team-a",
            role=role,
            allowed_lanes=principal_lanes,
        ),
        allowed_lanes=caller_lanes,
    )

    assert {fact["id"] for fact in facts} == expected
