"""Search wire contracts include result bodies, evidence, and ambient summaries."""

import base64
import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

QUERY = "releasepolicy"
VISIBLE = "releasepolicy VISIBLE_WORK_MEMORY"
AMBIENT = "AMBIENT_OUTSIDE_SECRET"
OUTSIDE = "releasepolicy FORBIDDEN_OTHER_MEMORY"
VIEW_TIME = "2026-03-01T00:00:00+00:00"


@pytest.fixture
def response_env(param_env):
    from lantai.models.tables import CognitiveRole, MemoryItem
    from lantai.storage.fts import sync_fts

    session_factory, _ = param_env
    recorded = datetime(2026, 1, 1, tzinfo=UTC)
    with session_factory() as session:
        for mid, namespace, content, role in (
            ("response-work", "work", VISIBLE, CognitiveRole.OBSERVATION),
            ("response-other", "other", OUTSIDE, CognitiveRole.OBSERVATION),
            ("response-ambient", "other", AMBIENT, CognitiveRole.RULE),
        ):
            session.add(
                MemoryItem(
                    id=mid,
                    namespace=namespace,
                    content=content,
                    role=role,
                    user_id="default",
                    confidence=0.95,
                    created_at=recorded,
                    valid_from=recorded,
                )
            )
        session.commit()
        for mid in ("response-work", "response-other", "response-ambient"):
            row = session.get(MemoryItem, mid)
            sync_fts(session, row.id, row.content)
        session.commit()
    return session_factory


@pytest.fixture
def response_client(response_env):
    from fastapi.testclient import TestClient

    from lantai.api.app import create_app
    from lantai.core.auth import Principal, get_current_user

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: Principal(user_id="default")
    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()


def _whole_http_response(response):
    ambient = response.headers.get("x-cognitive-context", "")
    decoded = base64.b64decode(ambient).decode("utf-8") if ambient else ""
    return response.text + decoded


@pytest.mark.parametrize("value", ["", "  ", 0, True, [], {}])
@pytest.mark.parametrize("request_type", ["search", "graph"])
def test_search_requests_reject_invalid_namespace(value, request_type):
    from lantai.api.routes_search import GraphExpandReq
    from lantai.models.schemas import SearchReq

    model = SearchReq if request_type == "search" else GraphExpandReq
    with pytest.raises(ValidationError, match="namespace"):
        model(query="部署检查", namespace=value)


@pytest.mark.parametrize("value", [None, "work", "all", " work "])
@pytest.mark.parametrize("request_type", ["search", "graph"])
def test_search_requests_preserve_exact_namespace(value, request_type):
    from lantai.api.routes_search import GraphExpandReq
    from lantai.models.schemas import SearchReq

    model = SearchReq if request_type == "search" else GraphExpandReq
    assert model(query="部署检查", namespace=value).namespace == value


@pytest.mark.parametrize("time_key", ["as_of", "as_of_recorded", "time_from", "time_to"])
def test_mcp_temporal_search_omits_unscoped_summary(response_env, time_key):
    from lantai.cli.mcp import handle_search

    response = handle_search({"query": QUERY, "force": True, time_key: VIEW_TIME})
    assert VISIBLE in json.dumps(response, ensure_ascii=False)
    assert "cognitive_summary" not in response
    assert AMBIENT not in json.dumps(response, ensure_ascii=False)


def test_unscoped_mcp_search_preserves_ambient_summary(response_env):
    from lantai.cli.mcp import handle_search

    response = handle_search({"query": QUERY, "force": True})
    assert VISIBLE in json.dumps(response, ensure_ascii=False)
    assert AMBIENT in response["cognitive_summary"]


@pytest.mark.parametrize("time_key", ["as_of", "as_of_recorded", "time_from", "time_to"])
def test_rest_temporal_search_omits_unscoped_header(response_client, time_key):
    response = response_client.post(
        "/search",
        json={"query": QUERY, "force": True, time_key: VIEW_TIME},
        headers={"X-Task": QUERY, "X-User-Id": "default"},
    )
    assert response.status_code == 200
    assert VISIBLE in response.text
    assert "x-cognitive-context" not in response.headers
    assert AMBIENT not in _whole_http_response(response)


def test_unscoped_rest_search_preserves_ambient_header(response_client):
    response = response_client.post(
        "/search",
        json={"query": QUERY, "force": True},
        headers={"X-Task": QUERY, "X-User-Id": "default"},
    )
    assert response.status_code == 200
    assert VISIBLE in response.text
    assert AMBIENT in _whole_http_response(response)


def test_mcp_namespace_filters_the_complete_response(response_env):
    from lantai.cli.mcp import handle_search

    response = handle_search({"query": QUERY, "force": True, "namespace": "work"})
    whole = json.dumps(response, ensure_ascii=False)
    assert VISIBLE in whole
    assert OUTSIDE not in whole
    assert AMBIENT not in whole
    assert "cognitive_summary" not in response


def test_rest_namespace_filters_body_evidence_and_header(response_client):
    response = response_client.post(
        "/search",
        json={"query": QUERY, "force": True, "namespace": "work"},
        headers={"X-Task": QUERY, "X-User-Id": "default"},
    )
    assert response.status_code == 200
    whole = _whole_http_response(response)
    assert VISIBLE in whole
    assert OUTSIDE not in whole
    assert AMBIENT not in whole
    assert "x-cognitive-context" not in response.headers


@pytest.mark.parametrize("value", ["", "  ", 0, True, [], {}])
@pytest.mark.parametrize(
    "handler", ["handle_search", "handle_graph_expand_search", "handle_cognitive_context"]
)
def test_mcp_rejects_invalid_namespace_before_gate(response_env, value, handler):
    from lantai.cli import mcp

    with pytest.raises(ValueError, match="namespace"):
        getattr(mcp, handler)({"query": "ok", "namespace": value})


@pytest.mark.mcp_full_surface
def test_namespace_is_advertised_without_default_space():
    from lantai.cli.mcp import handle

    listed = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
    for name in ("search", "graph_expand_search", "cognitive_context"):
        namespace = tools[name]["inputSchema"]["properties"]["namespace"]
        assert namespace["type"] == "string"
        assert "default" not in namespace


@pytest.mark.parametrize("constraint", ["user", "tenant", "agent", "lane", "empty_lanes"])
def test_rest_identity_scope_cannot_leak_through_header(response_client, response_env, constraint):
    from lantai.core.auth import Principal, get_current_user
    from lantai.models.tables import CognitiveRole, MemoryItem

    principal_kwargs = {"user_id": "default"}
    memory_kwargs = {"user_id": "default"}
    headers = {"X-Task": QUERY, "X-User-Id": "default"}
    if constraint == "user":
        memory_kwargs["user_id"] = "other-user"
        headers["X-User-Id"] = "other-user"
    elif constraint == "tenant":
        principal_kwargs["tenant_id"] = "tenant-work"
        memory_kwargs["tenant_id"] = "tenant-other"
        headers["X-Tenant-Id"] = "tenant-other"
    elif constraint == "agent":
        principal_kwargs["agent_id"] = "agent-work"
        memory_kwargs["agent_id"] = "agent-other"
    elif constraint == "lane":
        principal_kwargs["allowed_lanes"] = ["general"]
        memory_kwargs["lane"] = "rule"
    else:
        principal_kwargs["allowed_lanes"] = []
    secret = "IDENTITY_SCOPED_HEADER_SECRET"
    with response_env() as session:
        session.add(
            MemoryItem(
                id="response-identity",
                content=secret,
                role=CognitiveRole.RULE,
                confidence=1.0,
                **memory_kwargs,
            )
        )
        session.commit()
    principal = Principal(**principal_kwargs)
    response_client.app.dependency_overrides[get_current_user] = lambda: principal
    response = response_client.post(
        "/search", json={"query": QUERY, "force": True}, headers=headers
    )
    assert response.status_code == 200
    if constraint == "empty_lanes":
        assert response.json()["results"] == []
    else:
        assert VISIBLE in response.text
    assert secret not in _whole_http_response(response)
    assert "x-cognitive-context" not in response.headers


@pytest.mark.parametrize("value", ["", "  ", 0, True, [], {}])
@pytest.mark.parametrize("path", ["/search", "/search/graph_expand"])
def test_rest_invalid_namespace_returns_422_without_ambient_header(response_client, value, path):
    response = response_client.post(
        path,
        json={"query": QUERY, "namespace": value},
        headers={"X-Task": QUERY, "X-User-Id": "default"},
    )
    assert response.status_code == 422
    assert "namespace" in response.text
    assert "x-cognitive-context" not in response.headers
    assert AMBIENT not in _whole_http_response(response)


@pytest.mark.mcp_full_surface
@pytest.mark.parametrize("name", ["search", "graph_expand_search", "cognitive_context"])
def test_mcp_invalid_namespace_is_parameter_error(response_env, name):
    from lantai.cli.mcp import handle

    response = handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"query": "ok", "namespace": "  "}},
        }
    )
    assert response["error"]["code"] == -32602
    assert "namespace" in response["error"]["message"]


def test_mcp_cognitive_context_filters_structured_and_prompt_output(response_env):
    from lantai.cli.mcp import handle_cognitive_context

    response = handle_cognitive_context({"task": QUERY, "namespace": "work"})
    whole = json.dumps(response, ensure_ascii=False)
    assert VISIBLE in whole
    assert VISIBLE in response["prompt"]
    assert OUTSIDE not in whole
    assert AMBIENT not in whole


@pytest.mark.parametrize("exit_name", ["rest", "mcp"])
@pytest.mark.parametrize("invalid_view", ["superseded", "future"])
def test_current_search_summary_uses_only_current_rules(
    response_client, response_env, exit_name, invalid_view
):
    from lantai.cli.mcp import handle_search
    from lantai.cognition.late_correction import apply_supersede_correction
    from lantai.models.tables import CognitiveRole, MemoryItem

    secret = "CURRENT_SUMMARY_FORBIDDEN_RULE"
    allowed = "CURRENT_SUMMARY_ALLOWED_RULE"
    with response_env() as session:
        old = MemoryItem(
            id="summary-old",
            content=secret,
            role=CognitiveRole.RULE,
            user_id="default",
            confidence=1.0,
            event_time=datetime(2026, 1, 1, tzinfo=UTC),
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        )
        new = MemoryItem(
            id="summary-current",
            content=allowed,
            role=CognitiveRole.RULE,
            user_id="default",
            confidence=0.99,
            event_time=datetime(2026, 6, 1, tzinfo=UTC),
            valid_from=datetime(2026, 6, 1, tzinfo=UTC),
        )
        session.add(old)
        session.add(new)
        session.commit()
        if invalid_view == "superseded":
            result = apply_supersede_correction(old, new, session=session, reason="rule changed")
            session.commit()
            assert result["ok"] is True
            assert session.get(MemoryItem, old.id).lifecycle_status == "superseded"
        else:
            old.valid_from = datetime(2099, 1, 1, tzinfo=UTC)
            session.add(old)
            session.commit()

    if exit_name == "rest":
        response = response_client.post(
            "/search",
            json={"query": QUERY, "force": True},
            headers={"X-Task": QUERY, "X-User-Id": "default"},
        )
        assert response.status_code == 200
        assert VISIBLE in response.text
        whole = _whole_http_response(response)
    else:
        response = handle_search({"query": QUERY, "force": True})
        assert VISIBLE in json.dumps(response)
        whole = json.dumps(response)
    assert allowed in whole
    assert secret not in whole


@pytest.mark.parametrize("exit_name", ["rest", "mcp"])
@pytest.mark.parametrize("invalid_view", ["superseded", "future", "other_user", None])
def test_current_summary_probe_sources_are_authorized_and_current(
    response_client, response_env, exit_name, invalid_view
):
    from lantai.cli.mcp import handle_search
    from lantai.cognition.late_correction import apply_supersede_correction
    from lantai.models.tables import MemoryItem

    marker = "GOOD_PROBE" if invalid_view is None else "BAD_PROBE"
    with response_env() as session:
        item = MemoryItem(
            id="summary-probe",
            content=f"{QUERY} {marker}",
            user_id="other-user" if invalid_view == "other_user" else "default",
            confidence=0.1,
            event_time=datetime(2026, 1, 1, tzinfo=UTC),
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        )
        session.add(item)
        session.commit()
        if invalid_view == "superseded":
            new = MemoryItem(
                id="summary-probe-new",
                content="updated probe source",
                user_id="default",
                confidence=0.95,
                event_time=datetime(2026, 6, 1, tzinfo=UTC),
                valid_from=datetime(2026, 6, 1, tzinfo=UTC),
            )
            session.add(new)
            session.commit()
            result = apply_supersede_correction(item, new, session=session, reason="probe changed")
            session.commit()
            assert result["ok"] is True
        elif invalid_view == "future":
            item.valid_from = datetime(2099, 1, 1, tzinfo=UTC)
            session.add(item)
            session.commit()

    if exit_name == "rest":
        response = response_client.post(
            "/search",
            json={"query": QUERY, "force": True},
            headers={"X-Task": QUERY, "X-User-Id": "default"},
        )
        assert response.status_code == 200
        assert VISIBLE in response.text
        whole = _whole_http_response(response)
    else:
        response = handle_search({"query": QUERY, "force": True})
        assert VISIBLE in json.dumps(response)
        whole = json.dumps(response, ensure_ascii=False)
    if invalid_view is None:
        assert "GOOD_PROBE" in whole
    else:
        assert "BAD_PROBE" not in whole


@pytest.mark.parametrize("exit_name", ["rest", "mcp"])
@pytest.mark.parametrize("view", ["namespace", "as_of", "recorded", "window"])
def test_graph_response_keeps_scope_and_time_in_both_arrays(
    response_client, response_env, monkeypatch, exit_name, view
):
    from lantai.cli.mcp import handle_graph_expand_search
    from lantai.core.settings import settings
    from lantai.models.tables import MemoryEdge, MemoryItem

    monkeypatch.setattr(settings, "TEMPORAL_ASOF_STRICT", True)
    recorded = datetime(2026, 1, 1, tzinfo=UTC)
    with response_env() as session:
        for mid, namespace, content, future in (
            ("graph-allowed", "work", "GRAPH_ALLOWED_NEIGHBOR", False),
            ("graph-other", "other", "GRAPH_OTHER_NAMESPACE_SECRET", False),
            ("graph-future", "work", "GRAPH_FUTURE_SECRET", True),
        ):
            event_time = datetime(2099, 1, 1, tzinfo=UTC) if future else recorded
            session.add(
                MemoryItem(
                    id=mid,
                    namespace=namespace,
                    content=content,
                    user_id="default",
                    event_time=event_time,
                    event_time_precision="day",
                    valid_from=event_time,
                    created_at=datetime(2026, 7, 1, tzinfo=UTC) if future else recorded,
                )
            )
            session.add(
                MemoryEdge(
                    id=f"edge-{mid}",
                    source_memory_id="response-work",
                    target_memory_id=mid,
                    relation="supports",
                    confidence=0.95,
                    created_at=recorded,
                )
            )
        session.commit()

    params = {"query": QUERY, "namespace": "work"}
    if view == "as_of":
        params["as_of"] = VIEW_TIME
    elif view == "recorded":
        params["as_of_recorded"] = VIEW_TIME
    elif view == "window":
        params["time_from"] = "2026-01-01T00:00:00+00:00"
        params["time_to"] = VIEW_TIME
    if exit_name == "rest":
        response = response_client.post(
            "/search/graph_expand",
            json=params,
            headers={"X-Task": QUERY, "X-User-Id": "default"},
        )
        assert response.status_code == 200
        data = response.json()
        whole = _whole_http_response(response)
        assert "x-cognitive-context" not in response.headers
    else:
        data = handle_graph_expand_search(params)
        whole = json.dumps(data)
    assert VISIBLE in json.dumps(data["primary_results"])
    assert "GRAPH_ALLOWED_NEIGHBOR" in json.dumps(data["associated_memories"])
    assert OUTSIDE not in whole
    assert "GRAPH_OTHER_NAMESPACE_SECRET" not in whole
    assert "GRAPH_FUTURE_SECRET" not in whole
    assert AMBIENT not in whole


@pytest.mark.parametrize("time_key", ["as_of", "as_of_recorded", "time_from", "time_to"])
@pytest.mark.parametrize("invalid_time", ["not-a-date", ""])
def test_graph_rest_rejects_invalid_temporal_parameter(response_client, time_key, invalid_time):
    from fastapi.testclient import TestClient

    client = TestClient(response_client.app, raise_server_exceptions=False)
    try:
        response = client.post(
            "/search/graph_expand",
            json={"query": QUERY, time_key: invalid_time},
            headers={"X-Task": QUERY, "X-User-Id": "default"},
        )
    finally:
        client.close()
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", time_key]
    assert "x-cognitive-context" not in response.headers
    assert AMBIENT not in _whole_http_response(response)


@pytest.mark.parametrize(
    ("time_key", "zulu_time", "offset_time"),
    [
        ("as_of", "2026-03-01T00:00:00Z", "2026-03-01T08:00:00+08:00"),
        ("as_of_recorded", "2026-03-01T00:00:00Z", "2026-03-01T08:00:00+08:00"),
        ("time_from", "2026-01-01T00:00:00Z", "2026-01-01T08:00:00+08:00"),
        ("time_to", "2026-03-01T00:00:00Z", "2026-03-01T08:00:00+08:00"),
    ],
)
@pytest.mark.parametrize("time_format", ["zulu", "offset", "null"])
def test_graph_rest_accepts_valid_temporal_parameter(
    response_client, time_key, zulu_time, offset_time, time_format
):
    value = {"zulu": zulu_time, "offset": offset_time, "null": None}[time_format]
    response = response_client.post(
        "/search/graph_expand",
        json={"query": QUERY, "namespace": "work", time_key: value},
    )
    assert response.status_code == 200
    assert VISIBLE in json.dumps(response.json()["primary_results"])


@pytest.mark.parametrize(
    ("endpoint", "scope_key"),
    [
        ("/search", "lanes"),
        ("/search", "domain"),
        ("/search", "memory_types"),
        ("/search", "shared_scope"),
        ("/search/graph_expand", "domain"),
    ],
)
def test_rest_explicit_scope_is_not_widened_by_ambient_summary(
    response_client, response_env, endpoint, scope_key
):
    from lantai.models.tables import CognitiveRole, MemoryItem

    secret = "EXPLICIT_SCOPE_AMBIENT_SECRET"
    forbidden = {
        "lane": "rule",
        "domain": "agent",
        "memory_type": "episodic",
        "shared_scope": "swarm_shared",
    }
    with response_env() as session:
        session.add(
            MemoryItem(
                id="scope-rule",
                content=secret,
                role=CognitiveRole.RULE,
                user_id="default",
                confidence=1.0,
                **forbidden,
            )
        )
        session.commit()
    selected = {
        "lanes": ["general"],
        "domain": "user",
        "memory_types": ["text"],
        "shared_scope": "private",
    }
    response = response_client.post(
        endpoint,
        json={"query": QUERY, "force": True, scope_key: selected[scope_key]},
        headers={"X-Task": QUERY, "X-User-Id": "default"},
    )
    assert response.status_code == 200
    assert VISIBLE in response.text
    assert secret not in _whole_http_response(response)
    assert "x-cognitive-context" not in response.headers


@pytest.mark.parametrize("scope_key", ["domain", "shared_scope"])
def test_mcp_explicit_scope_does_not_include_ambient_summary(response_env, scope_key):
    from lantai.cli.mcp import handle_search

    selected = {"domain": "user", "shared_scope": "private"}
    response = handle_search({"query": QUERY, "force": True, scope_key: selected[scope_key]})
    assert VISIBLE in json.dumps(response)
    assert "cognitive_summary" not in response
    assert AMBIENT not in json.dumps(response)


@pytest.mark.parametrize(
    ("endpoint", "status", "root_path"),
    [
        pytest.param("/cognitive/context", 422, "", id="context-422-plain"),
        pytest.param("/cognitive/context", 422, "/lantai", id="context-422-mounted"),
        pytest.param("/cognitive/context", 401, "", id="context-401-plain"),
        pytest.param("/cognitive/context", 401, "/lantai", id="context-401-mounted"),
        pytest.param("/cognitive/context/prompt", 422, "", id="prompt-422-plain"),
        pytest.param("/cognitive/context/prompt", 422, "/lantai", id="prompt-422-mounted"),
        pytest.param("/cognitive/context/prompt", 401, "", id="prompt-401-plain"),
        pytest.param("/cognitive/context/prompt", 401, "/lantai", id="prompt-401-mounted"),
    ],
)
def test_cognitive_error_response_has_no_ambient_header(
    response_client, monkeypatch, endpoint, status, root_path
):
    """Rejected cognitive requests cannot acquire an unscoped summary header."""
    from fastapi.testclient import TestClient

    from lantai.core.auth import get_current_user

    client = TestClient(response_client.app, root_path=root_path)
    headers = {"X-Task": QUERY, "X-User-Id": "default"}
    params = {"task": QUERY, "namespace": "work"}
    try:
        control = client.get(f"{root_path}/health", headers=headers)
        assert control.status_code == 200
        assert AMBIENT in _whole_http_response(control)

        if status == 401:
            monkeypatch.delitem(response_client.app.dependency_overrides, get_current_user)
            headers["Authorization"] = "Bearer invalid-cognitive-summary-key"
        else:
            params["top_k"] = 0
        response = client.get(f"{root_path}{endpoint}", params=params, headers=headers)
    finally:
        client.close()

    assert response.status_code == status, response.text
    if status == 422:
        assert response.json()["detail"][0]["loc"] == ["query", "top_k"]
    assert "x-cognitive-context" not in response.headers
    assert AMBIENT not in _whole_http_response(response)
