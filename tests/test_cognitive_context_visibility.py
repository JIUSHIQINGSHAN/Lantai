"""Current cognitive context must preserve the caller's full visibility scope."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from lantai.cognition.context import CognitiveContextBuilder
from lantai.core.acl import Principal
from lantai.core.auth import get_current_user
from lantai.models.tables import CognitiveRole, FailureRecord, MemoryItem

NOW = datetime(2026, 12, 4, tzinfo=UTC)


def _memory(memory_id: str, **overrides) -> MemoryItem:
    values = {
        "id": memory_id,
        "key": memory_id,
        "content": f"context content {memory_id}",
        "role": CognitiveRole.OBSERVATION,
        "memory_type": "semantic",
        "status": "active",
        "user_id": "owner",
        "tenant_id": "tenant-a",
        "agent_id": "agent-a",
        "namespace": "work",
        "lane": "fact",
        "confidence": 0.9,
        "created_at": NOW,
        "updated_at": NOW,
        "valid_from": datetime(2026, 1, 1, tzinfo=UTC),
    }
    values.update(overrides)
    return MemoryItem(**values)


def _principal(**overrides) -> Principal:
    values = {
        "user_id": "owner",
        "tenant_id": "tenant-a",
        "agent_id": "agent-a",
        "allowed_lanes": ["fact"],
    }
    values.update(overrides)
    return Principal(**values)


def _records(ctx) -> list[dict]:
    return [
        record
        for name in ("facts", "experience", "beliefs", "rules", "principles")
        for record in getattr(ctx, name)
    ]


@pytest.mark.parametrize(
    "foreign_scope",
    [{"tenant_id": "tenant-b"}, {"agent_id": "agent-b"}, {"lane": "private"}],
    ids=["tenant", "agent", "lane"],
)
def test_context_applies_full_identity_before_rendering(param_env, foreign_scope):
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("allowed"))
        session.add(_memory("forbidden", **foreign_scope))
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=_principal()).build("context")

    assert {item["id"] for item in _records(ctx)} == {"allowed"}
    assert "context content allowed" in ctx.to_prompt()
    assert "forbidden" not in ctx.to_prompt()


@pytest.fixture()
def context_client(param_env):
    from lantai.api import routes_cognitive
    from lantai.api.app import app

    session_factory, _ = param_env

    def scoped_session():
        with session_factory() as session:
            yield session

    saved_overrides = app.dependency_overrides.copy()
    app.dependency_overrides[routes_cognitive.get_session_dep] = scoped_session
    app.dependency_overrides[get_current_user] = lambda: _principal()
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)


@pytest.mark.parametrize("path", ["/cognitive/context", "/cognitive/context/prompt"])
def test_rest_context_namespace_is_exact(param_env, context_client, monkeypatch, path):
    from lantai.core import time as time_module

    monkeypatch.setattr(time_module, "utcnow", lambda: NOW)
    session_factory, _ = param_env
    denied_rows = [
        _memory("outside-space", namespace="personal", role=CognitiveRole.RULE),
        _memory("other-tenant", tenant_id="tenant-b"),
        _memory("other-agent", agent_id="agent-b"),
        _memory("other-user", user_id="someone-else"),
        _memory("private-lane", lane="private"),
        _memory("withdrawn", status="retracted"),
        _memory("archived", status="archived"),
        _memory("superseded", lifecycle_status="superseded"),
        _memory("retired", lifecycle_status="retired"),
        _memory("future", valid_from=datetime(2027, 1, 1, tzinfo=UTC)),
    ]
    denied_ids = [row.id for row in denied_rows]
    with session_factory() as session:
        session.add(_memory("in-work"))
        session.add_all(denied_rows)
        session.add(
            FailureRecord(
                id="unscoped-failure",
                user_id="owner",
                tenant_id="tenant-a",
                task="context",
                action="operation",
                expected="success",
                actual="unscoped-failure",
                lesson="unscoped-failure",
                created_at=NOW,
            )
        )
        session.commit()

    response = context_client.get(
        path,
        params={"task": "context", "namespace": "work"},
        headers={"X-Task": "context", "X-User-Id": "owner", "X-Tenant-Id": "tenant-a"},
    )

    assert response.status_code == 200, response.text
    assert "context content in-work" in response.text
    for denied_id in denied_ids:
        assert denied_id not in response.text
    assert "unscoped-failure" not in response.text
    assert "x-cognitive-context" not in response.headers


@pytest.mark.parametrize(
    "hidden_state",
    [
        {"lifecycle_status": "retired"},
        {"valid_from": datetime(2027, 1, 1, tzinfo=UTC)},
    ],
    ids=["active-but-retired", "not-yet-effective"],
)
def test_context_current_view_excludes_retired_and_future(param_env, monkeypatch, hidden_state):
    from lantai.core import time as time_module

    monkeypatch.setattr(time_module, "utcnow", lambda: NOW)
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("visible"))
        session.add(_memory("not-current", **hidden_state))
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=_principal()).build("context")

    assert {item["id"] for item in _records(ctx)} == {"visible"}
    assert "not-current" not in ctx.to_prompt()


@pytest.mark.parametrize("namespace", [None, "work"])
def test_failures_do_not_bypass_tenant_or_namespace(param_env, namespace):
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("visible"))
        for failure_id, tenant in [("own-failure", "tenant-a"), ("foreign-failure", "tenant-b")]:
            session.add(
                FailureRecord(
                    id=failure_id,
                    user_id="owner",
                    tenant_id=tenant,
                    task="context",
                    action="operation",
                    expected="success",
                    actual=failure_id,
                    lesson=f"lesson {failure_id}",
                    created_at=NOW,
                )
            )
        session.commit()
        ctx = CognitiveContextBuilder(
            session,
            principal=_principal(agent_id=None, allowed_lanes=None),
            namespace=namespace,
        ).build("context")

    assert {item["id"] for item in _records(ctx)} == {"visible"}
    assert {item["id"] for item in ctx.failures} == (
        {"own-failure"} if namespace is None else set()
    )
    assert "foreign-failure" not in ctx.to_prompt()


@pytest.mark.parametrize("identity_scope", [{"agent_id": "agent-a"}, {"allowed_lanes": ["fact"]}])
def test_unscoped_failure_cannot_bypass_agent_or_lane_binding(param_env, identity_scope):
    principal = _principal(**{"agent_id": None, "allowed_lanes": None, **identity_scope})
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("visible"))
        session.add(
            FailureRecord(
                id="unproven-scope",
                user_id="owner",
                tenant_id="tenant-a",
                task="context",
                action="operation",
                expected="success",
                actual="unproven-scope",
                created_at=NOW,
            )
        )
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=principal).build("context")

    assert {item["id"] for item in _records(ctx)} == {"visible"}
    assert ctx.failures == []
    assert "unproven-scope" not in ctx.to_prompt()


@pytest.mark.parametrize("namespace", [None, "work", "all", " work ", "WORK"])
def test_context_preserves_namespace_exactness_and_legacy_default(param_env, namespace):
    session_factory, _ = param_env
    with session_factory() as session:
        for memory_id, space in [
            ("work-row", "work"),
            ("all-row", "all"),
            ("padded-row", " work "),
            ("uppercase-row", "WORK"),
        ]:
            session.add(_memory(memory_id, namespace=space))
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=_principal(), namespace=namespace).build(
            "context"
        )

    expected = {
        None: {"work-row", "all-row", "padded-row", "uppercase-row"},
        "work": {"work-row"},
        "all": {"all-row"},
        " work ": {"padded-row"},
        "WORK": {"uppercase-row"},
    }
    assert {item["id"] for item in _records(ctx)} == expected[namespace]


@pytest.mark.parametrize("namespace", ["", "   ", True, 123, [], {}])
def test_context_rejects_invalid_namespace(param_env, namespace):
    session_factory, _ = param_env
    with session_factory() as session:
        with pytest.raises(ValueError, match="namespace"):
            CognitiveContextBuilder(session, principal=_principal(), namespace=namespace)


@pytest.mark.parametrize("path", ["/cognitive/context", "/cognitive/context/prompt"])
@pytest.mark.parametrize("namespace", ["", "   "])
def test_rest_context_rejects_blank_namespace(context_client, path, namespace):
    response = context_client.get(path, params={"namespace": namespace})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("lanes", [None, [], ["fact"]])
def test_context_none_and_empty_lane_authorization_differ(param_env, lanes):
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("fact-row"))
        session.add(_memory("private-row", lane="private"))
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=_principal(allowed_lanes=lanes)).build(
            "context"
        )

    expected = {"fact-row", "private-row"} if lanes is None else ({"fact-row"} if lanes else set())
    assert {item["id"] for item in _records(ctx)} == expected


@pytest.mark.parametrize("role", ["admin", "system"])
def test_context_admin_still_obeys_explicit_namespace_and_lanes(param_env, role):
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("visible-other-owner", user_id="other", tenant_id="tenant-b"))
        session.add(_memory("other-namespace", namespace="personal"))
        session.add(_memory("other-lane", lane="private"))
        session.commit()
        ctx = CognitiveContextBuilder(
            session, principal=_principal(role=role), namespace="work"
        ).build("context")

    assert {item["id"] for item in _records(ctx)} == {"visible-other-owner"}


def test_context_null_ownership_and_same_tenant_shared_agent_remain_visible(param_env):
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("legacy-null", user_id=None, tenant_id=None, agent_id=None))
        session.add(_memory("shared", agent_id="agent-b", shared_scope="swarm_shared"))
        session.add(
            _memory(
                "foreign-shared",
                tenant_id="tenant-b",
                agent_id="agent-b",
                shared_scope="swarm_shared",
            )
        )
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=_principal()).build("context")

    assert {item["id"] for item in _records(ctx)} == {"legacy-null", "shared"}


def test_context_keeps_unknown_time_expired_and_weakened_rows(param_env, monkeypatch):
    from lantai.core import time as time_module

    monkeypatch.setattr(time_module, "utcnow", lambda: NOW)
    session_factory, _ = param_env
    with session_factory() as session:
        session.add(_memory("unknown-time", event_time=None, event_time_precision=""))
        session.add(_memory("expired", valid_to=datetime(2026, 6, 1, tzinfo=UTC)))
        session.add(_memory("weakened", lifecycle_status="weakened"))
        session.commit()
        ctx = CognitiveContextBuilder(session, principal=_principal()).build("context")

    assert {item["id"] for item in _records(ctx)} == {"unknown-time", "expired", "weakened"}
