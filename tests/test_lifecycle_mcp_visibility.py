"""MCP search's automatic summary obeys the current memory visibility policy."""

from datetime import UTC, datetime, timedelta

import pytest

from lantai.cli.mcp import handle_search
from lantai.cognition.late_correction import apply_supersede_correction
from lantai.core.acl import Principal
from lantai.core.time import utcnow
from lantai.models.tables import CognitiveRole, ConflictEvent, MemoryItem
from lantai.runtime.middleware import build_cognitive_summary
from lantai.services.record_ops_service import archive_memory
from lantai.storage.fts import sync_fts


def _add_rule(session, memory_id, content, **kwargs):
    values = {
        "user_id": "default",
        "confidence": 0.9,
        "role": CognitiveRole.RULE,
        **kwargs,
    }
    item = MemoryItem(
        id=memory_id,
        content=content,
        **values,
    )
    session.add(item)
    session.commit()
    sync_fts(session, item.id, item.content)
    session.commit()
    return item


def test_mcp_search_summary_does_not_reintroduce_superseded_rule(param_env):
    session_factory, _ = param_env
    old_text = "deployment policy old: use region east"
    new_text = "deployment policy current: use region west"
    with session_factory() as session:
        old = _add_rule(session, "rule-old", old_text)
        new = _add_rule(
            session,
            "rule-current",
            new_text,
            event_time=utcnow() - timedelta(days=1),
        )
        correction = apply_supersede_correction(old, new, session=session)
        session.commit()
        assert correction["ok"] is True

    result = handle_search({"query": "deployment policy", "force": True})

    result_ids = {row["memory"]["id"] for row in result["results"]}
    assert "rule-current" in result_ids
    assert "rule-old" not in result_ids
    summary = result["cognitive_summary"]
    assert new_text in summary
    assert old_text not in summary


@pytest.mark.parametrize(
    "hidden_scope",
    [
        pytest.param({"agent_id": "agent-b"}, id="peer-private"),
        pytest.param({"tenant_id": "tenant-b"}, id="foreign-tenant"),
        pytest.param({"lane": "secret"}, id="forbidden-lane"),
        pytest.param({"federation_id": "federation-b"}, id="foreign-federation"),
        pytest.param({"tenant_id": None}, id="incomplete-federation-owner"),
    ],
)
def test_mcp_summary_uses_the_same_full_identity_as_search(param_env, monkeypatch, hidden_scope):
    from lantai.core.settings import settings

    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {"agent-a": ["general"]})
    monkeypatch.setattr(
        settings,
        "AGENT_FEDERATION_BINDINGS",
        {"tenant-a|default|agent-a": "federation-a"},
    )
    visible_scope = {
        "tenant_id": "tenant-a",
        "agent_id": "agent-a",
        "federation_id": "federation-a",
    }
    visible_text = "deployment policy visible: use region west"
    hidden_text = "deployment policy hidden: use secret region east"
    session_factory, _ = param_env
    with session_factory() as session:
        _add_rule(session, "rule-hidden", hidden_text, **{**visible_scope, **hidden_scope})
        _add_rule(session, "rule-visible", visible_text, **visible_scope)

    result = handle_search(
        {"query": "deployment policy", "force": True, "user_id": "default", **visible_scope}
    )

    result_ids = {row["memory"]["id"] for row in result["results"]}
    assert "rule-visible" in result_ids
    assert "rule-hidden" not in result_ids
    assert "cognitive_summary" not in result
    summary = build_cognitive_summary(
        "deployment policy", principal=Principal(user_id="default", **visible_scope)
    )
    assert visible_text in summary
    assert hidden_text not in summary


def test_mcp_search_summary_excludes_future_rule(param_env):
    session_factory, _ = param_env
    visible_text = "deployment policy current: use region west"
    future_text = "deployment policy future: use secret region east"
    with session_factory() as session:
        _add_rule(session, "rule-current", visible_text)
        _add_rule(
            session,
            "rule-future",
            future_text,
            valid_from=utcnow() + timedelta(days=1),
        )

    result = handle_search({"query": "deployment policy", "force": True})

    assert "rule-future" not in {row["memory"]["id"] for row in result["results"]}
    assert visible_text in result["cognitive_summary"]
    assert future_text not in result["cognitive_summary"]


@pytest.mark.parametrize(
    "hidden_scope, request_scope",
    [
        pytest.param({"lifecycle_status": "superseded"}, {}, id="superseded-probe"),
        pytest.param({"lifecycle_status": "retired"}, {}, id="retired-probe"),
        pytest.param({"user_id": "other-user"}, {}, id="no-identity-foreign-probe"),
        pytest.param(
            {"agent_id": "agent-b"},
            {"user_id": "default", "agent_id": "agent-a"},
            id="peer-private-probe",
        ),
        pytest.param({"federation_id": "foreign-federation"}, {}, id="foreign-federation-probe"),
        pytest.param({"valid_from": "future"}, {}, id="future-probe"),
    ],
)
def test_mcp_summary_probe_does_not_reintroduce_hidden_memory(
    param_env, hidden_scope, request_scope
):
    hidden_scope = dict(hidden_scope)
    if hidden_scope.get("valid_from") == "future":
        hidden_scope["valid_from"] = utcnow() + timedelta(days=1)
    session_factory, _ = param_env
    with session_factory() as session:
        _add_rule(session, "rule-current", "deployment policy visible rule")
        _add_rule(
            session,
            "hidden-observation",
            "deployment hidden_probe credential",
            role=CognitiveRole.OBSERVATION,
            confidence=0.4,
            **hidden_scope,
        )

    result = handle_search({"query": "deployment policy", "force": True, **request_scope})

    if request_scope:
        assert "cognitive_summary" not in result
        summary = build_cognitive_summary("deployment policy", principal=Principal(**request_scope))
    else:
        summary = result["cognitive_summary"]
    assert "visible rule" in summary
    assert "hidden_probe" not in summary


@pytest.mark.parametrize("temporal_param", ["as_of", "as_of_recorded", "time_from", "time_to"])
def test_mcp_historical_search_does_not_append_current_summary(param_env, temporal_param):
    session_factory, _ = param_env
    with session_factory() as session:
        _add_rule(session, "rule-current", "deployment policy visible rule")

    result = handle_search(
        {"query": "deployment policy", "force": True, temporal_param: utcnow().isoformat()}
    )

    assert result["results"]
    assert "cognitive_summary" not in result


def test_mcp_history_preserves_corrected_text_and_archive_stops_recall(param_env):
    session_factory, _ = param_env
    old_text = "deployment policy historical rule: use region east"
    new_text = "deployment policy current rule: use region west"
    historical_time = datetime(2024, 3, 1, tzinfo=UTC)
    correction_time = datetime(2024, 6, 1, tzinfo=UTC)
    with session_factory() as session:
        old = _add_rule(
            session,
            "rule-historical",
            old_text,
            version=1,
            valid_from=datetime(2024, 1, 1, tzinfo=UTC),
            event_time=historical_time,
            event_time_precision="second",
        )
        new = _add_rule(
            session,
            "rule-current",
            new_text,
            version=2,
            event_time=correction_time,
            event_time_precision="second",
        )
        correction = apply_supersede_correction(old, new, session=session)
        session.commit()
        assert correction["ok"] is True

    request = {
        "query": "deployment policy",
        "force": True,
        "as_of": historical_time.isoformat(),
    }
    result = handle_search(request)
    historical = next(row for row in result["results"] if row["memory"]["id"] == "rule-historical")
    assert historical["document"] == old_text
    assert historical["visibility"]["view"] == "as_of"
    assert historical["visibility"]["version"] == 1
    assert historical["visibility"]["matched_by"] == "validity"
    assert "superseded" in historical["visibility"]["non_current_reasons"]
    assert "cognitive_summary" not in result

    with session_factory() as session:
        archived = archive_memory(
            "rule-historical", reason="archive historical rule", session=session
        )
        assert archived["ok"] is True

    result = handle_search(request)
    assert "rule-historical" not in {row["memory"]["id"] for row in result["results"]}


@pytest.mark.parametrize(
    "rule_scope",
    [
        pytest.param({}, id="current-private"),
        pytest.param(
            {"agent_id": "agent-b", "shared_scope": "swarm_shared"}, id="same-federation-shared"
        ),
        pytest.param({"lifecycle_status": "weakened"}, id="weakened-still-visible"),
        pytest.param({"valid_to": "past"}, id="expired-soft-policy-preserved"),
    ],
)
def test_mcp_summary_preserves_visible_current_rules(param_env, monkeypatch, rule_scope):
    from lantai.core.settings import settings

    monkeypatch.setattr(
        settings,
        "AGENT_FEDERATION_BINDINGS",
        {"tenant-a|default|agent-a": "federation-a"},
    )
    caller_scope = {
        "user_id": "default",
        "tenant_id": "tenant-a",
        "agent_id": "agent-a",
        "federation_id": "federation-a",
    }
    rule_scope = {**caller_scope, **rule_scope}
    if rule_scope.get("valid_to") == "past":
        rule_scope["valid_to"] = utcnow() - timedelta(days=1)
    session_factory, _ = param_env
    with session_factory() as session:
        _add_rule(session, "rule-visible", "deployment policy visible rule", **rule_scope)

    result = handle_search({"query": "deployment policy", "force": True, **caller_scope})

    assert "rule-visible" in {row["memory"]["id"] for row in result["results"]}
    assert "cognitive_summary" not in result
    summary = build_cognitive_summary("deployment policy", principal=Principal(**caller_scope))
    assert "deployment policy visible rule" in summary


@pytest.mark.parametrize("status", ["archived", "retracted"])
def test_mcp_summary_excludes_inactive_rule_and_probe(param_env, status):
    session_factory, _ = param_env
    with session_factory() as session:
        _add_rule(session, "rule-visible", "deployment policy visible rule")
        _add_rule(
            session,
            "rule-inactive",
            "deployment policy hidden_inactive rule",
            status=status,
            confidence=0.4,
        )

    result = handle_search({"query": "deployment policy", "force": True})

    assert "visible rule" in result["cognitive_summary"]
    assert "hidden_inactive" not in result["cognitive_summary"]


@pytest.mark.parametrize("probe_source", ["fuzzy", "conflict"])
def test_hidden_probe_does_not_consume_visible_probe_limit(param_env, probe_source):
    session_factory, _ = param_env
    with session_factory() as session:
        _add_rule(session, "rule-visible", "deployment policy visible rule")
        for memory_id, agent_id, confidence, content in (
            ("observation-hidden", "agent-b", 0.1, "deployment hidden_probe value"),
            ("observation-visible", "agent-a", 0.4, "deployment visible_probe value"),
        ):
            _add_rule(
                session,
                memory_id,
                content,
                agent_id=agent_id,
                role=CognitiveRole.OBSERVATION,
                confidence=confidence,
            )
            if probe_source == "conflict":
                session.add(
                    ConflictEvent(
                        id=f"conflict-{memory_id}",
                        memory_id=memory_id,
                        incoming_ref="deployment updated value",
                        status="open",
                    )
                )
        session.commit()

    result = handle_search(
        {
            "query": "deployment policy",
            "force": True,
            "user_id": "default",
            "agent_id": "agent-a",
        }
    )

    assert "cognitive_summary" not in result
    summary = build_cognitive_summary(
        "deployment policy", principal=Principal(user_id="default", agent_id="agent-a")
    )
    assert "visible rule" in summary
    assert "hidden_probe" not in summary
    assert "visible_probe" in summary
