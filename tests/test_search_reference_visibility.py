"""References in visible rows must obey the same search scope as their targets."""

import base64
import json
from datetime import UTC, datetime

import pytest

from lantai.cognition.late_correction import apply_supersede_correction
from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.models.tables import MemoryItem
from lantai.retrieval.graph_retriever import graph_augmented_search
from lantai.retrieval.hybrid import hybrid_search
from tests.support.search_visibility import ORIGIN, VIEW, seed_memory
from tests.support.search_visibility import visibility_env as _visibility_env

visibility_env = _visibility_env

QUERY = "referencebeacon"
OLD_ID = "reference-visible-old"
OLD_TEXT = "referencebeacon ALLOWED_OLD_BODY"
NEW_ID = "REFERENCE_FORBIDDEN_SUCCESSOR_ID"
NEW_TEXT = "REFERENCE_FORBIDDEN_SUCCESSOR_BODY"
MARKER = "\u5df2\u66f4\u6b63"


@pytest.fixture
def reference_env(visibility_env, monkeypatch):
    monkeypatch.setattr(settings, "RERANKER_ENABLED", False)
    monkeypatch.setattr(settings, "TEMPORAL_ASOF_STRICT", False)
    monkeypatch.setattr(settings, "SHELL_HOOK_SUPERSEDED_GUARD", True)
    return visibility_env


def _corrected_pair(env, **successor_scope):
    seed_memory(env, OLD_ID, OLD_TEXT, event_time=ORIGIN)
    successor = {"event_time": datetime(2026, 6, 1, tzinfo=UTC)}
    successor.update(successor_scope)
    seed_memory(env, NEW_ID, NEW_TEXT, **successor)
    with env[0]() as session:
        result = apply_supersede_correction(
            session.get(MemoryItem, OLD_ID),
            session.get(MemoryItem, NEW_ID),
            session=session,
            reason="reference visibility contract",
        )
        session.commit()
        assert result["ok"] is True
        old = session.get(MemoryItem, OLD_ID)
        assert old.lifecycle_status == "superseded"
        assert old.superseded_by == NEW_ID


def _core_search(**scope):
    return hybrid_search(
        QUERY,
        top_k=5,
        use_rerank=False,
        namespace="work",
        principal=Principal(user_id="default"),
        **scope,
    )


def _public_response(exit_name):
    if exit_name == "core":
        rows = _core_search()
        return rows, json.dumps(rows, default=str, ensure_ascii=False)
    if exit_name == "mcp":
        from lantai.cli.mcp import handle_search

        response = handle_search({"query": QUERY, "namespace": "work", "force": True})
        return response["results"], json.dumps(response, default=str, ensure_ascii=False)
    if exit_name == "graph":
        response = graph_augmented_search(
            QUERY, namespace="work", principal=Principal(user_id="default")
        )
        return response["primary_results"], json.dumps(response, default=str, ensure_ascii=False)

    from fastapi.testclient import TestClient

    from lantai.api.app import create_app
    from lantai.core.auth import get_current_user

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: Principal(user_id="default")
    client = TestClient(app)
    try:
        response = client.post(
            "/search",
            json={"query": QUERY, "namespace": "work", "force": True, "use_rerank": False},
            headers={"X-Task": QUERY, "X-User-Id": "default"},
        )
        assert response.status_code == 200
        ambient = response.headers.get("x-cognitive-context", "")
        decoded = base64.b64decode(ambient).decode("utf-8") if ambient else ""
        return response.json()["results"], response.text + decoded
    finally:
        client.close()


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("exit_name", ["core", "rest", "mcp", "graph"])
@pytest.mark.parametrize("missing_timestamp", [False, True])
def test_cross_namespace_successor_is_hidden_in_complete_response(
    reference_env, monkeypatch, lightmem, exit_name, missing_timestamp
):
    _corrected_pair(reference_env, namespace="other")
    if missing_timestamp:
        with reference_env[0]() as session:
            old = session.get(MemoryItem, OLD_ID)
            old.superseded_at = None
            session.add(old)
            session.commit()
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)

    rows, whole = _public_response(exit_name)

    old = next(row["memory"] for row in rows if row["memory"]["id"] == OLD_ID)
    assert OLD_TEXT in whole
    assert old["content"].count(MARKER) == 1
    assert NEW_ID not in whole
    assert NEW_TEXT not in whole
    assert "superseded_by" in old
    assert old["superseded_by"] is None
    with reference_env[0]() as session:
        assert session.get(MemoryItem, OLD_ID).superseded_by == NEW_ID


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize(
    "view", [{"as_of": VIEW}, {"time_from": ORIGIN}, {"time_to": VIEW}, {"as_of_recorded": VIEW}]
)
def test_hidden_successor_history_does_not_add_current_marker(
    reference_env, monkeypatch, lightmem, view
):
    _corrected_pair(reference_env, namespace="other")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)

    rows = _core_search(**view)

    old = next(row["memory"] for row in rows if row["memory"]["id"] == OLD_ID)
    assert old["content"] == OLD_TEXT
    assert old["superseded_by"] is None
    assert NEW_ID not in json.dumps(rows, default=str, ensure_ascii=False)


@pytest.mark.parametrize("lightmem", [False, True])
def test_hidden_successor_guard_off_only_redacts_reference(reference_env, monkeypatch, lightmem):
    _corrected_pair(reference_env, namespace="other")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    monkeypatch.setattr(settings, "SHELL_HOOK_SUPERSEDED_GUARD", False)

    rows = _core_search()

    old = next(row["memory"] for row in rows if row["memory"]["id"] == OLD_ID)
    assert old["content"] == OLD_TEXT
    assert old["superseded_by"] is None
    assert NEW_ID not in json.dumps(rows, default=str, ensure_ascii=False)


@pytest.mark.parametrize("lightmem", [False, True])
def test_core_preserves_visible_successor_reference(reference_env, monkeypatch, lightmem):
    _corrected_pair(reference_env, indexed=False)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)

    rows = _core_search()

    assert [row["memory"]["id"] for row in rows] == [OLD_ID]
    old = next(row["memory"] for row in rows if row["memory"]["id"] == OLD_ID)
    assert old["superseded_by"] == NEW_ID


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("blocked_scope", ["user", "recorded"])
def test_core_hides_successor_outside_identity_or_recorded_view(
    reference_env, monkeypatch, lightmem, blocked_scope
):
    overrides = (
        {"user_id": "other-user"}
        if blocked_scope == "user"
        else {"created_at": datetime(2026, 7, 3, tzinfo=UTC)}
    )
    _corrected_pair(reference_env, **overrides)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)

    rows = _core_search(**({"as_of_recorded": VIEW} if blocked_scope == "recorded" else {}))

    old = next(row["memory"] for row in rows if row["memory"]["id"] == OLD_ID)
    whole = json.dumps(rows, default=str, ensure_ascii=False)
    assert OLD_TEXT in whole
    assert NEW_ID not in whole
    assert NEW_TEXT not in whole
    assert "superseded_by" in old
    assert old["superseded_by"] is None
    with reference_env[0]() as session:
        assert session.get(MemoryItem, OLD_ID).superseded_by == NEW_ID
