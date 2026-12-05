"""Lifecycle visibility at the real cognitive-context build boundary."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from lantai.cognition.context import CognitiveContextBuilder
from lantai.cognition.lifecycle import KnowledgeLifecycleManager
from lantai.core.acl import Principal
from lantai.models.tables import CognitiveRole, FailureRecord, LifecycleStatus, MemoryItem


def _row(memory_id: str, **overrides) -> MemoryItem:
    fields = {
        "id": memory_id,
        "content": f"Lifecycle baseline memory {memory_id}",
        "role": CognitiveRole.OBSERVATION,
        "user_id": "user-a",
        "tenant_id": "tenant-a",
        "agent_id": "agent-a",
        "federation_id": "fed-a",
        "lane": "fact",
        "status": "active",
        "confidence": 0.9,
    }
    return MemoryItem(**(fields | overrides))


def _principal(**overrides) -> Principal:
    fields = {
        "user_id": "user-a",
        "tenant_id": "tenant-a",
        "agent_id": "agent-a",
        "federation_id": "fed-a",
        "allowed_lanes": ["fact"],
    }
    return Principal(**(fields | overrides))


def _build(session_factory, rows, principal):
    with session_factory() as session:
        session.add_all(rows)
        session.commit()
        return CognitiveContextBuilder(session, principal=principal).build(
            "Lifecycle baseline", top_k=20
        )


@pytest.mark.parametrize(
    "hidden_fields",
    [
        {"agent_id": "agent-b", "federation_id": None},
        {"agent_id": "agent-b"},
        {"federation_id": "fed-b", "shared_scope": "swarm_shared"},
        {"user_id": None, "shared_scope": "swarm_shared"},
        {"tenant_id": None, "shared_scope": "swarm_shared"},
        {"user_id": "user-b", "shared_scope": "swarm_shared"},
        {"tenant_id": "tenant-b", "shared_scope": "swarm_shared"},
        {"lane": "secret"},
    ],
    ids=[
        "legacy-federation-peer-private",
        "same-federation-peer-private",
        "foreign-federation-shared",
        "federation-without-owner",
        "federation-without-tenant",
        "foreign-owner-shared",
        "foreign-tenant-shared",
        "unauthorized-lane",
    ],
)
def test_context_respects_agent_and_federation_scope(param_env, hidden_fields):
    session_factory, _ = param_env
    context = _build(
        session_factory,
        [
            _row("own-private"),
            _row("peer-shared", agent_id="agent-b", shared_scope="swarm_shared"),
            _row("legacy", agent_id=None, federation_id=None, user_id=None, tenant_id=None),
            _row("hidden", **hidden_fields),
        ],
        _principal(),
    )

    assert {record["id"] for record in context.facts} == {
        "own-private",
        "peer-shared",
        "legacy",
    }
    assert "hidden" not in context.to_prompt()


@pytest.mark.parametrize(
    "principal_fields",
    [{"federation_id": None}, {"tenant_id": None}, {"user_id": None}],
    ids=["missing-federation", "missing-tenant", "missing-user"],
)
def test_context_unbound_principal_does_not_read_federated_rows(param_env, principal_fields):
    session_factory, _ = param_env
    principal = _principal(**principal_fields)
    user_id = principal.user_id or "default"
    context = _build(
        session_factory,
        [
            _row("federated", user_id=user_id),
            _row("legacy", federation_id=None, user_id=user_id),
        ],
        principal,
    )

    assert [record["id"] for record in context.facts] == ["legacy"]
    assert "federated" not in context.to_prompt()


@pytest.mark.parametrize("role", ["user", "admin", "system"])
def test_context_current_view_excludes_future_validity(param_env, monkeypatch, role):
    session_factory, _ = param_env
    now = datetime(2026, 1, 15, 12, tzinfo=UTC)
    monkeypatch.setattr("lantai.core.time.utcnow", lambda: now)
    with session_factory() as session:
        session.add_all(
            [
                _row("current", valid_from=now - timedelta(days=1)),
                _row("begins-now", valid_from=now),
                _row("future", valid_from=now + timedelta(days=1)),
                _row("unknown-time", valid_from=now),
                _row(
                    "expired",
                    valid_from=now - timedelta(days=2),
                    valid_to=now - timedelta(days=1),
                ),
            ]
        )
        session.flush()
        # SQL NULL avoids the column default replacing an explicit Python None.
        session.exec(
            update(MemoryItem).where(MemoryItem.id == "unknown-time").values(valid_from=None)
        )
        session.commit()
        context = CognitiveContextBuilder(session, principal=_principal(role=role)).build(
            "Lifecycle baseline", top_k=20
        )

    assert {record["id"] for record in context.facts} == {
        "current",
        "begins-now",
        "unknown-time",
        "expired",
    }
    assert "future" not in context.to_prompt()


def test_context_failures_respect_tenant_and_preserve_legacy_rows(param_env):
    session_factory, _ = param_env
    rows = [
        FailureRecord(
            id=record_id,
            user_id=user_id,
            tenant_id=tenant_id,
            task="Lifecycle baseline",
            action="read memory",
            expected="authorized context",
            actual="failed operation",
            lesson=f"Lifecycle baseline lesson {record_id}",
        )
        for record_id, user_id, tenant_id in [
            ("own-failure", "user-a", "tenant-a"),
            ("legacy-failure", "user-a", None),
            ("foreign-tenant-failure", "user-a", "tenant-b"),
            ("foreign-user-failure", "user-b", "tenant-a"),
        ]
    ]

    context = _build(session_factory, rows, _principal(agent_id=None, allowed_lanes=None))

    assert {record["id"] for record in context.failures} == {"own-failure", "legacy-failure"}
    prompt = context.to_prompt()
    assert "lesson own-failure" in prompt
    assert "lesson legacy-failure" in prompt
    assert "foreign-tenant-failure" not in prompt
    assert "foreign-user-failure" not in prompt

    scoped_context = _build(session_factory, [], _principal())
    assert scoped_context.failures == []
    assert "lesson own-failure" not in scoped_context.to_prompt()
    assert "lesson legacy-failure" not in scoped_context.to_prompt()


@pytest.mark.parametrize("role", ["user", "admin", "system"])
def test_context_retired_rule_stops_injection_after_real_transition(param_env, role):
    session_factory, _ = param_env
    with session_factory() as session:
        current = _row("current-rule", role=CognitiveRole.RULE)
        weakened = _row("weakened-rule", role=CognitiveRole.RULE, confidence=0.4)
        retiring = _row("retired-rule", role=CognitiveRole.RULE, confidence=0.4)
        session.add_all([current, weakened, retiring])
        session.commit()
        lifecycle = KnowledgeLifecycleManager(session)
        lifecycle.weaken(weakened)
        lifecycle.weaken(retiring)
        session.commit()

        builder = CognitiveContextBuilder(session, principal=_principal(role=role))
        before = builder.build("Lifecycle baseline", top_k=20)
        assert {record["id"] for record in before.rules} == {
            "current-rule",
            "weakened-rule",
            "retired-rule",
        }

        lifecycle.retire(retiring)
        session.commit()
        assert retiring.status == "active"
        assert retiring.lifecycle_status == LifecycleStatus.RETIRED
        after = builder.build("Lifecycle baseline", top_k=20)

    assert {record["id"] for record in after.rules} == {"current-rule", "weakened-rule"}
    prompt = after.to_prompt()
    assert "current-rule" in prompt
    assert "weakened-rule" in prompt
    assert "retired-rule" not in prompt
