"""Read-side tenant and lane contracts through real Bearer authentication."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lantai.core.auth import Principal, create_api_key
from lantai.models.tables import ConflictEvent, MemoryEdge, MemoryItem


@pytest.fixture
def scoped_rows(param_env, monkeypatch):
    from lantai.api import routes_conflicts, routes_edges
    from lantai.core.settings import settings

    monkeypatch.setattr(settings, "API_KEY", "")
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {})
    sf, _ = param_env
    token, api_key = create_api_key("alice", ["general"])
    with sf() as s:
        s.add(api_key)
        for suffix, tenant, lane in (
            ("own", "tenant-a", "general"),
            ("tenant", "tenant-b", "general"),
            ("lane", "tenant-a", "private"),
        ):
            for side in ("root", "tail"):
                s.add(
                    MemoryItem(
                        id=f"{suffix}-{side}",
                        content=f"{suffix} {side} synthetic content",
                        user_id="alice",
                        tenant_id=tenant,
                        lane=lane,
                    )
                )
            for relation in ("supersedes", "causes"):
                s.add(
                    MemoryEdge(
                        id=f"{suffix}-{relation}",
                        source_memory_id=f"{suffix}-root",
                        target_memory_id=f"{suffix}-tail",
                        relation=relation,
                        confidence=0.9,
                        user_id="alice",
                        tenant_id=tenant,
                    )
                )
            s.add(
                ConflictEvent(
                    id=f"conf-{suffix}",
                    memory_id=f"{suffix}-root",
                    incoming_ref=f"{suffix} synthetic incoming statement",
                    rule_name="scope-contract",
                )
            )
        s.commit()

    app = FastAPI()
    app.include_router(routes_edges.router)
    app.include_router(routes_conflicts.router)
    headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"}
    with TestClient(app) as client:
        yield client, headers, sf


@pytest.mark.parametrize("hidden", ["tenant", "lane"])
def test_bearer_edge_reads_obey_tenant_and_lane(scoped_rows, hidden):
    client, headers, _ = scoped_rows
    own = client.get("/edges/own-root", headers=headers)
    assert own.status_code == 200
    assert {edge["id"] for edge in own.json()["edges"]} == {"own-supersedes", "own-causes"}

    response = client.get(f"/edges/{hidden}-root", headers=headers)
    assert response.status_code == 200
    assert response.json()["edges"] == []


@pytest.mark.parametrize("hidden", ["tenant", "lane", "user"])
@pytest.mark.parametrize("hidden_endpoint", ["source", "target"])
def test_bearer_edge_delete_checks_each_endpoint_scope(scoped_rows, hidden, hidden_endpoint):
    client, headers, sf = scoped_rows
    changes = {
        "tenant": {"tenant_id": "tenant-b"},
        "lane": {"lane": "private"},
        "user": {"user_id": "bob"},
    }[hidden]
    values = {
        "id": "hidden-endpoint",
        "content": "synthetic endpoint outside the current scope",
        "user_id": "alice",
        "tenant_id": "tenant-a",
        "lane": "general",
        **changes,
    }
    source, target = (
        ("hidden-endpoint", "own-root")
        if hidden_endpoint == "source"
        else ("own-root", "hidden-endpoint")
    )
    with sf() as s:
        s.add(MemoryItem(**values))
        # Edge attribution is authorized: the missing check is its endpoint scope.
        s.add(
            MemoryEdge(
                id="mixed-delete",
                source_memory_id=source,
                target_memory_id=target,
                relation="supports",
                user_id="alice",
                tenant_id="tenant-a",
            )
        )
        s.commit()

    own = client.delete("/edges/own-causes", headers=headers)
    assert own.status_code == 200, own.text
    with sf() as s:
        assert s.get(MemoryEdge, "own-causes") is None
        assert s.get(MemoryEdge, "mixed-delete") is not None

    denied = client.delete("/edges/mixed-delete", headers=headers)
    assert denied.status_code == 403, denied.text
    with sf() as s:
        assert s.get(MemoryEdge, "mixed-delete") is not None


def test_bearer_empty_lanes_cannot_delete_existing_edge(scoped_rows):
    client, headers, sf = scoped_rows
    token, key = create_api_key("alice", ["general"])
    key.allowed_lanes = []
    with sf() as s:
        s.add(key)
        s.commit()
        assert s.get(MemoryEdge, "own-causes") is not None

    empty_headers = {**headers, "Authorization": f"Bearer {token}"}
    denied = client.delete("/edges/own-causes", headers=empty_headers)
    assert denied.status_code == 403, denied.text
    with sf() as s:
        assert s.get(MemoryEdge, "own-causes") is not None
    own = client.delete("/edges/own-causes", headers=headers)
    assert own.status_code == 200, own.text


@pytest.mark.parametrize("both_missing", [False, True])
def test_bearer_owner_can_clean_orphaned_edge(scoped_rows, both_missing):
    client, headers, sf = scoped_rows
    with sf() as s:
        s.add(
            MemoryEdge(
                id="orphan-delete",
                source_memory_id="missing-source",
                target_memory_id="missing-target" if both_missing else "own-root",
                relation="supports",
                user_id="alice",
                tenant_id="tenant-a",
            )
        )
        s.commit()
    response = client.delete("/edges/orphan-delete", headers=headers)
    assert response.status_code == 200, response.text
    with sf() as s:
        assert s.get(MemoryEdge, "orphan-delete") is None


def test_bearer_edge_attribution_still_restricts_delete(scoped_rows):
    client, headers, sf = scoped_rows
    with sf() as s:
        edge = s.get(MemoryEdge, "own-causes")
        edge.user_id = "bob"
        s.add(edge)
        s.commit()
    response = client.delete("/edges/own-causes", headers=headers)
    assert response.status_code == 403, response.text
    with sf() as s:
        assert s.get(MemoryEdge, "own-causes") is not None


def test_admin_can_delete_edge_outside_endpoint_scope(scoped_rows, monkeypatch):
    from lantai.core.settings import settings

    client, _, sf = scoped_rows
    monkeypatch.setattr(settings, "API_KEY", "synthetic-admin-key")
    response = client.delete(
        "/edges/tenant-causes",
        headers={"X-API-Key": "synthetic-admin-key", "X-Tenant-Id": "tenant-a"},
    )
    assert response.status_code == 200, response.text
    with sf() as s:
        assert s.get(MemoryEdge, "tenant-causes") is None


@pytest.mark.parametrize("hidden", ["tenant", "lane"])
@pytest.mark.parametrize("chain", ["supersed-chain", "causal-chain"])
def test_bearer_chain_reads_obey_tenant_and_lane(scoped_rows, hidden, chain):
    client, headers, _ = scoped_rows
    own = client.get(f"/edges/own-root/{chain}", headers=headers)
    assert own.status_code == 200
    assert len(own.json()["chain"]) == 1

    response = client.get(f"/edges/{hidden}-root/{chain}", headers=headers)
    assert response.status_code == 200
    assert response.json()["chain"] == []


def test_batch_and_single_edges_share_scoped_visibility(scoped_rows):
    from lantai.services.edge_service import list_edges, list_edges_batch

    principal = Principal(user_id="alice", tenant_id="tenant-a", allowed_lanes=["general"])
    ids = ["own-root", "tenant-root", "lane-root"]
    batch = list_edges_batch(ids, principal=principal)
    assert {edge["id"] for edge in batch["own-root"]} == {"own-supersedes", "own-causes"}
    assert batch["tenant-root"] == []
    assert batch["lane-root"] == []
    for mid in ids:
        assert batch[mid] == list_edges(mid, principal=principal)["edges"]


def test_bearer_conflict_reads_share_resolve_scope(scoped_rows):
    client, headers, sf = scoped_rows
    response = client.get("/conflicts", headers=headers)
    assert response.status_code == 200
    assert [event["id"] for event in response.json()["events"]] == ["conf-own"]
    assert "synthetic incoming statement" in response.text

    for hidden in ("tenant", "lane"):
        denied = client.post(
            f"/conflicts/conf-{hidden}/resolve",
            headers=headers,
            json={"decision": "dismissed", "note": "scope control"},
        )
        assert denied.status_code == 403
        with sf() as s:
            assert s.get(ConflictEvent, f"conf-{hidden}").status == "open"

    own = client.post(
        "/conflicts/conf-own/resolve",
        headers=headers,
        json={"decision": "resolved", "note": "own scope"},
    )
    assert own.status_code == 200
    assert own.json()["status"] == "resolved"


@pytest.mark.parametrize("hidden", ["tenant", "lane"])
@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_scope_edge_requires_both_endpoints(scoped_rows, hidden, reverse):
    from lantai.services.edge_service import list_edges_batch

    client, headers, sf = scoped_rows
    visible_id = "mixed-visible"
    hidden_id = f"{hidden}-tail"
    source, target = (hidden_id, visible_id) if reverse else (visible_id, hidden_id)
    with sf() as s:
        s.add(
            MemoryItem(
                id=visible_id,
                content="synthetic visible endpoint",
                user_id="alice",
                tenant_id="tenant-a",
                lane="general",
            )
        )
        for relation in ("supersedes", "causes"):
            s.add(
                MemoryEdge(
                    id=f"mixed-{relation}",
                    source_memory_id=source,
                    target_memory_id=target,
                    relation=relation,
                    confidence=0.9,
                )
            )
        s.commit()

    edges = client.get(f"/edges/{visible_id}", headers=headers)
    assert edges.status_code == 200
    assert edges.json()["edges"] == []
    causal = client.get(
        f"/edges/{visible_id}/causal-chain",
        params={"direction": "backward" if reverse else "forward"},
        headers=headers,
    )
    assert causal.status_code == 200
    assert causal.json()["chain"] == []
    supersed = client.get(f"/edges/{source}/supersed-chain", headers=headers)
    assert supersed.status_code == 200
    assert supersed.json()["chain"] == []
    principal = Principal(user_id="alice", tenant_id="tenant-a", allowed_lanes=["general"])
    assert list_edges_batch([visible_id], principal=principal)[visible_id] == []


@pytest.mark.parametrize("memory_id", ["missing", "null-owner"])
def test_invisible_conflict_cannot_be_resolved_by_guessing_its_id(scoped_rows, memory_id):
    client, headers, sf = scoped_rows
    with sf() as s:
        if memory_id == "null-owner":
            s.add(MemoryItem(id=memory_id, content="synthetic legacy item", lane="general"))
        s.add(
            ConflictEvent(
                id="invisible-conflict",
                memory_id=memory_id,
                incoming_ref="synthetic incoming",
                rule_name="scope-contract",
            )
        )
        s.commit()
    response = client.post(
        "/conflicts/invisible-conflict/resolve",
        headers=headers,
        json={"decision": "dismissed", "note": "must remain open"},
    )
    assert response.status_code == 403
    with sf() as s:
        assert s.get(ConflictEvent, "invisible-conflict").status == "open"


def test_memory_read_scope_smoke_with_legacy_and_bound_lanes(monkeypatch):
    from lantai.core.acl import memory_is_visible, read_lanes
    from lantai.core.settings import settings

    principal = Principal(
        user_id="alice", tenant_id="tenant-a", agent_id="reader", allowed_lanes=["private"]
    )
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {"reader": ["general"]})
    assert read_lanes(principal) == ["general"]
    assert read_lanes(None) is None
    assert memory_is_visible(principal, user_id="alice", tenant_id="tenant-a", lane="general")
    assert memory_is_visible(principal, user_id=None, tenant_id=None, lane="general")
    assert not memory_is_visible(principal, user_id="alice", tenant_id="tenant-b", lane="general")
    assert not memory_is_visible(principal, user_id="bob", lane="general")
    assert not memory_is_visible(principal, user_id="alice", lane="private")
    assert not memory_is_visible(None, user_id="alice", lane="private", allowed_lanes=["general"])


@pytest.mark.parametrize("hidden", ["tenant", "lane"])
def test_supersed_chain_stops_at_first_invisible_hop(scoped_rows, hidden):
    client, headers, sf = scoped_rows
    chain_ids = ["chain-start", f"{hidden}-tail", "chain-visible", "chain-end"]
    with sf() as s:
        for mid in (chain_ids[0], chain_ids[2], chain_ids[3]):
            s.add(
                MemoryItem(
                    id=mid,
                    content="synthetic chain",
                    user_id="alice",
                    tenant_id="tenant-a",
                    lane="general",
                )
            )
        for index, (source, target) in enumerate(zip(chain_ids, chain_ids[1:])):
            s.add(
                MemoryEdge(
                    id=f"chain-edge-{index}",
                    source_memory_id=source,
                    target_memory_id=target,
                    relation="supersedes",
                    confidence=0.9,
                )
            )
        s.commit()
    own = client.get("/edges/chain-visible/supersed-chain", headers=headers)
    assert own.status_code == 200
    assert len(own.json()["chain"]) == 1
    response = client.get("/edges/chain-start/supersed-chain", headers=headers)
    assert response.status_code == 200
    assert response.json()["chain"] == []


@pytest.mark.parametrize("hidden", ["tenant", "lane"])
def test_hidden_conflict_cannot_expose_its_terminal_status(scoped_rows, hidden):
    client, headers, sf = scoped_rows
    with sf() as s:
        event = s.get(ConflictEvent, f"conf-{hidden}")
        event.status = "resolved"
        s.add(event)
        s.commit()
    response = client.post(
        f"/conflicts/conf-{hidden}/resolve",
        headers=headers,
        json={"decision": "dismissed", "note": "scope check before status"},
    )
    assert response.status_code == 403
    assert "resolved" not in response.text
