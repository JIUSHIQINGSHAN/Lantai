"""Graph and atomic-fact scope contracts using real SQLite and Bearer auth."""

from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lantai.core.auth import Principal, create_api_key
from lantai.core.time import iso_utc, utcnow
from lantai.models.tables import FactAtomic, FactEntity, MemoryEdge, MemoryItem


def _principal(lanes=None):
    return Principal(
        user_id="alice",
        tenant_id="tenant-a",
        allowed_lanes=lanes if lanes is not None else ["general", "fact"],
    )


def _memory(mid, **changes):
    attrs = {
        "id": mid,
        "content": f"scopeaudit synthetic {mid}",
        "user_id": "alice",
        "tenant_id": "tenant-a",
        "lane": "general",
    }
    attrs.update(changes)
    return MemoryItem(**attrs)


def _fact(fid, source, **changes):
    attrs = {
        "id": fid,
        "statement": f"scopeaudit synthetic {fid}",
        "predicate": "scope_relation",
        "confidence": 0.9,
        "user_id": "alice",
        "tenant_id": "tenant-a",
        "source_memory_id": source,
    }
    attrs.update(changes)
    return FactAtomic(**attrs)


def _entity(fid, name="scopeaudit"):
    return FactEntity(fact_id=fid, entity_name=name, role="subject")


def _edge(eid, source, target, **changes):
    attrs = {
        "id": eid,
        "source_memory_id": source,
        "target_memory_id": target,
        "relation": "supports",
        "confidence": 0.9,
        "user_id": "alice",
        "tenant_id": "tenant-a",
    }
    attrs.update(changes)
    return MemoryEdge(**attrs)


@pytest.mark.parametrize("lanes", [["general"], ["general", "fact"]])
def test_bearer_graph_primary_and_attached_facts_obey_scope(param_env, monkeypatch, lanes):
    from lantai.api import routes_search
    from lantai.core.settings import settings
    from lantai.retrieval import hybrid

    sf, _ = param_env
    monkeypatch.setattr(settings, "API_KEY", "")
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {})
    token, key = create_api_key("alice", lanes)
    with sf() as s:
        s.add_all(
            [
                key,
                _memory("own"),
                _memory("other-tenant", tenant_id="tenant-b"),
                _memory("other-lane", lane="private"),
                _fact("own-fact", "own"),
                _fact("wrong-tenant-fact", "own", tenant_id="tenant-b"),
            ]
        )
        s.commit()

    class VectorStore:
        def search(self, *args, **kwargs):
            return [{"id": mid, "distance": 0.05} for mid in ("own", "other-tenant", "other-lane")]

        def search_batch(self, *args, **kwargs):
            return []

    app = FastAPI()
    app.include_router(routes_search.router)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hybrid, "get_vector_store", lambda: VectorStore())
        with TestClient(app) as client:
            response = client.post(
                "/search/graph_expand",
                headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"},
                json={"query": "scopeaudit", "top_k": 10},
            )
    assert response.status_code == 200, response.text
    body = response.json()
    assert {item["memory"]["id"] for item in body["primary_results"]} == {"own"}
    assert [fact["id"] for fact in body["primary_results"][0]["atomic_facts"]] == ["own-fact"]
    assert {item["content"] for item in body["associated_memories"]} == {
        "scopeaudit synthetic own-fact"
    }


def test_graph_route_keeps_final_primary_lane_boundary(param_env, monkeypatch):
    """The route rechecks an upstream payload's real memory lane."""
    from lantai.api import routes_search
    from lantai.core.settings import settings
    from lantai.retrieval import graph_retriever

    sf, _ = param_env
    monkeypatch.setattr(settings, "API_KEY", "")
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {})
    token, key = create_api_key("alice", ["general"])
    with sf() as s:
        s.add(key)
        s.commit()
    monkeypatch.setattr(
        graph_retriever,
        "graph_augmented_search",
        lambda **kwargs: {
            "query": kwargs["query"],
            "primary_results": [
                {"memory": {"id": "own", "lane": "general"}},
                {"memory": {"id": "hidden", "lane": "private"}},
            ],
            "associated_memories": [{"content": "source-authorized fact", "lane": "fact"}],
        },
    )
    app = FastAPI()
    app.include_router(routes_search.router)
    with TestClient(app) as client:
        response = client.post(
            "/search/graph_expand",
            headers={"Authorization": f"Bearer {token}"},
            json={"query": "scopeaudit"},
        )
    assert response.status_code == 200
    assert response.json()["primary_results"] == [{"memory": {"id": "own", "lane": "general"}}]
    assert response.json()["associated_memories"] == [
        {"content": "source-authorized fact", "lane": "fact"}
    ]


@pytest.mark.parametrize("hidden", ["tenant", "lane", "user"])
def test_rejected_neighbors_cannot_feed_fact_expansion(param_env, hidden):
    from lantai.retrieval.graph_retriever import expand_graph_associations

    sf, _ = param_env
    changes = {
        "tenant": {"tenant_id": "tenant-b"},
        "lane": {"lane": "private"},
        "user": {"user_id": "bob"},
    }[hidden]
    with sf() as s:
        s.add_all(
            [
                _memory("seed"),
                _memory("visible"),
                _memory("hidden", **changes),
                _edge("visible-edge", "seed", "visible"),
                _edge("hidden-edge", "seed", "hidden"),
                _fact("visible-fact", "visible"),
                _fact("hidden-fact", "hidden", user_id=None, tenant_id=None),
            ]
        )
        s.commit()
        expanded = expand_graph_associations(["seed"], session=s, principal=_principal())
    contents = {item["content"] for item in expanded}
    assert "scopeaudit synthetic visible-fact" in contents
    assert "scopeaudit synthetic hidden" not in contents
    assert "scopeaudit synthetic hidden-fact" not in contents


@pytest.mark.parametrize("hidden", ["tenant", "lane", "user", "missing", "inactive"])
def test_hidden_seed_cannot_bridge_to_visible_rows(param_env, hidden):
    from lantai.retrieval.graph_retriever import expand_graph_associations

    sf, _ = param_env
    changes = {
        "tenant": {"tenant_id": "tenant-b"},
        "lane": {"lane": "private"},
        "user": {"user_id": "bob"},
        "missing": {},
        "inactive": {"status": "archived"},
    }[hidden]
    with sf() as s:
        s.add_all([_memory("visible"), _edge("edge", "seed", "visible")])
        if hidden != "missing":
            s.add(_memory("seed", **changes))
        s.commit()
        expanded = expand_graph_associations(["seed"], session=s, principal=_principal())
        assert expanded == []
        positive = expand_graph_associations(["visible"], session=s, principal=_principal())
        assert positive == []


def test_graph_does_not_walk_another_tenants_edge(param_env):
    from lantai.retrieval.graph_retriever import expand_graph_associations

    sf, _ = param_env
    with sf() as s:
        s.add_all(
            [
                _memory("seed"),
                _memory("own"),
                _memory("hidden"),
                _edge("own-edge", "seed", "own"),
                _edge("hidden-edge", "seed", "hidden", tenant_id="tenant-b"),
            ]
        )
        s.commit()
        expanded = expand_graph_associations(["seed"], session=s, principal=_principal())
    assert {item["memory_id"] for item in expanded} == {"own"}


@pytest.mark.parametrize(
    "hidden",
    [
        "fact-tenant",
        "fact-user",
        "fact-future",
        "fact-expired",
        "source-tenant",
        "source-user",
        "source-lane",
        "source-future",
        "source-expired",
    ],
)
def test_fact_entity_second_hop_obeys_row_source_and_validity_scope(param_env, hidden):
    from lantai.retrieval.graph_retriever import expand_graph_associations

    sf, _ = param_env
    past = utcnow() - timedelta(days=1)
    future = utcnow() + timedelta(days=1)
    fact_changes = {
        "fact-tenant": {"tenant_id": "tenant-b"},
        "fact-user": {"user_id": "bob"},
        "fact-future": {"valid_from": iso_utc(future)},
        "fact-expired": {"valid_to": iso_utc(past)},
    }.get(hidden, {})
    source_changes = {
        "source-tenant": {"tenant_id": "tenant-b"},
        "source-user": {"user_id": "bob"},
        "source-lane": {"lane": "private"},
        "source-future": {"valid_from": future},
        "source-expired": {"valid_to": past},
    }.get(hidden, {})
    with sf() as s:
        s.add_all(
            [
                _memory("seed"),
                _memory("second"),
                _memory("hidden", **source_changes),
                _fact("seed-fact", "seed"),
                _fact("second-fact", "second"),
                _fact("hidden-fact", "hidden", **fact_changes),
                _entity("seed-fact"),
                _entity("second-fact"),
                _entity("hidden-fact"),
            ]
        )
        s.commit()
        expanded = expand_graph_associations(
            ["seed"], session=s, principal=_principal(), max_expanded=100
        )
    assert {item["content"] for item in expanded} == {
        "scopeaudit synthetic seed-fact",
        "scopeaudit synthetic second-fact",
    }


@pytest.mark.parametrize("changes", [{"tenant_id": "tenant-b"}, {"valid_from": "2999-01-01"}])
def test_first_hop_fact_requires_its_own_scope(param_env, changes):
    from lantai.retrieval.graph_retriever import expand_graph_associations

    sf, _ = param_env
    with sf() as s:
        s.add_all(
            [
                _memory("seed"),
                _fact("own-fact", "seed"),
                _fact("hidden-fact", "seed", **changes),
            ]
        )
        s.commit()
        expanded = expand_graph_associations(["seed"], session=s, principal=_principal())
    assert [item["content"] for item in expanded] == ["scopeaudit synthetic own-fact"]


def test_fact_output_inherits_real_source_lane_permission(param_env):
    from lantai.retrieval.graph_retriever import expand_graph_associations

    sf, _ = param_env
    with sf() as s:
        s.add_all([_memory("seed"), _fact("own-fact", "seed")])
        s.commit()
        visible = expand_graph_associations(["seed"], session=s, principal=_principal(["general"]))
        assert len(visible) == 1
        assert visible[0]["lane"] == "fact"
        assert expand_graph_associations(["seed"], session=s, principal=_principal(["fact"])) == []


def test_wanbi_query_checks_source_and_fact_scope_before_limit(param_env):
    from lantai.retrieval.wanbi_retriever import search_atomic_facts_by_query

    sf, _ = param_env
    with sf() as s:
        s.add_all(
            [
                _memory("own"),
                _memory("hidden", lane="private"),
                _fact("hidden-source-fact", "hidden"),
                _fact("hidden-tenant-fact", "own", tenant_id="tenant-b"),
                _fact("future-fact", "own", valid_from="2999-01-01"),
                _fact("own-fact", "own"),
            ]
        )
        s.commit()
        facts = search_atomic_facts_by_query(s, "scopeaudit", principal=_principal(), limit=1)
    assert [fact["id"] for fact in facts] == ["own-fact"]


@pytest.mark.parametrize("method", ["query", "entity", "predicate"])
def test_direct_facts_apply_source_lanes_and_empty_bindings(param_env, method):
    from lantai.retrieval.wanbi_retriever import (
        get_facts_by_entity,
        get_facts_by_predicate,
        search_atomic_facts_by_query,
    )

    sf, _ = param_env
    with sf() as s:
        s.add_all(
            [
                _memory("own"),
                _memory("private", lane="private"),
                _fact("own-fact", "own"),
                _fact("private-fact", "private"),
                _fact("sourceless-fact", None),
                _entity("own-fact"),
                _entity("private-fact"),
                _entity("sourceless-fact"),
            ]
        )
        s.commit()

        def read(principal):
            if method == "query":
                return search_atomic_facts_by_query(s, "scopeaudit", principal=principal)
            if method == "entity":
                return get_facts_by_entity(s, "scopeaudit", principal=principal)
            return get_facts_by_predicate(s, "scope_relation", principal=principal)

        unrestricted = Principal(user_id="alice", tenant_id="tenant-a", allowed_lanes=None)
        assert {fact["id"] for fact in read(unrestricted)} == {
            "own-fact",
            "private-fact",
            "sourceless-fact",
        }
        assert {fact["id"] for fact in read(_principal(["general"]))} == {"own-fact"}
        assert read(_principal([])) == []


def test_fact_scope_and_validity_clauses_smoke(param_env):
    from sqlmodel import col, select

    from lantai.retrieval.wanbi_retriever import (
        fact_read_scope,
        fact_source_alive_clause,
        fact_validity_clause,
    )

    sf, _ = param_env
    with sf() as s:
        s.add_all(
            [
                _memory("own"),
                _memory("private", lane="private"),
                _fact("own-fact", "own"),
                _fact("private-fact", "private"),
                _fact("future-fact", "own", valid_from="2999-01-01"),
            ]
        )
        s.commit()
        stmt = (
            select(FactAtomic)
            .outerjoin(MemoryItem, col(FactAtomic.source_memory_id) == col(MemoryItem.id))
            .where(fact_source_alive_clause())
            .where(fact_read_scope(_principal(["general"])))
            .where(fact_validity_clause(include_source=True))
        )
        assert [fact.id for fact in s.exec(stmt).all()] == ["own-fact"]


@pytest.mark.parametrize("principal_kind", ["none", "unbounded"])
@pytest.mark.parametrize("retrieval_path", ["fallback", "vector", "rerank"])
def test_graph_explicit_lanes_bound_successor_fact_attachment(
    param_env, monkeypatch, principal_kind, retrieval_path
):
    from lantai.core.settings import settings
    from lantai.retrieval import hybrid
    from lantai.retrieval.graph_retriever import graph_augmented_search
    from lantai.retrieval.wanbi_retriever import search_atomic_facts_by_query
    from lantai.storage.fts import sync_fts

    sf, _ = param_env
    principal = (
        None
        if principal_kind == "none"
        else Principal(user_id="default", tenant_id="tenant-a", allowed_lanes=None)
    )
    with sf() as s:
        old = _memory(
            "old-general",
            user_id="default",
            superseded_by="private-successor",
            lifecycle_status="superseded",
        )
        successor = _memory("private-successor", user_id="default", lane="private")
        s.add_all(
            [
                old,
                successor,
                _fact("own-fact", old.id, user_id="default"),
                _fact("private-fact", successor.id, user_id="default"),
            ]
        )
        s.flush()
        sync_fts(s, old.id, old.content)
        sync_fts(s, successor.id, successor.content)
        s.commit()
        # Positive control: both real facts exist and match the unrestricted query.
        assert {fact["id"] for fact in search_atomic_facts_by_query(s, "scopeaudit")} == {
            "own-fact",
            "private-fact",
        }

    class VectorStore:
        def search(self, *args, **kwargs):
            if retrieval_path == "fallback":
                return []
            return [{"id": "old-general", "distance": 0.05}]

        def search_batch(self, *args, **kwargs):
            return []

    def rerank(query, docs, top_k, **kwargs):
        return [
            {"index": index, "score": 0.9, "document": document}
            for index, document in enumerate(docs[:top_k])
        ]

    monkeypatch.setattr(settings, "RERANKER_ENABLED", retrieval_path == "rerank")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hybrid, "get_vector_store", lambda: VectorStore())
        mp.setattr(hybrid, "rerank", rerank)
        with sf() as s:
            response = graph_augmented_search(
                "scopeaudit", session=s, allowed_lanes=["general"], principal=principal
            )

    assert {item["memory"]["id"] for item in response["primary_results"]} == {"old-general"}
    result = response["primary_results"][0]
    if retrieval_path == "rerank":
        assert result["score_mode"] == "reranker"
    elif retrieval_path == "vector":
        assert result["score_mode"] == "rrf"
    else:
        assert "score_mode" not in result
    assert {fact["id"] for fact in result["atomic_facts"]} == {"own-fact"}
    assert {item["content"] for item in response["associated_memories"]} == {
        "scopeaudit synthetic own-fact"
    }
