"""Exact namespaces and authorization before external reranking."""

import pytest

from lantai.core.acl import Principal
from lantai.core.settings import settings
from lantai.retrieval.hybrid import RetrievalParams, hybrid_search
from lantai.storage.fts import search_fts, search_fts_bm25, sync_fts
from tests.support.search_visibility import seed_memory
from tests.support.search_visibility import visibility_env as _visibility_env

visibility_env = _visibility_env


@pytest.mark.parametrize("value", [None, "default", "work", "all", " work "])
def test_optional_namespace_preserves_exact_value(value):
    from lantai.core.acl import validate_optional_namespace

    assert validate_optional_namespace(value) == value


@pytest.mark.parametrize("value", ["", "  ", 0, True, [], {}])
def test_invalid_namespace_is_rejected(value):
    from lantai.core.acl import validate_optional_namespace

    with pytest.raises(ValueError, match="namespace"):
        validate_optional_namespace(value)


@pytest.mark.parametrize("lightmem", [False, True])
def test_lane_authorization_precedes_remote_reranking(visibility_env, monkeypatch, lightmem):
    from lantai.retrieval import hybrid

    seed_memory(visibility_env, "allowed", "visibility beacon allowed", lane="fact")
    seed_memory(visibility_env, "denied", "visibility beacon secret", lane="rule")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    captured = []

    def external_rerank(query, documents, top_k, **kwargs):
        captured.extend(documents)
        return [{"index": i, "document": doc, "score": 0.9} for i, doc in enumerate(documents)]

    monkeypatch.setattr(hybrid, "rerank", external_rerank)
    results = hybrid_search(
        "visibility beacon",
        top_k=5,
        lanes=["fact", "rule"],
        principal=Principal(user_id="default", allowed_lanes=["fact"]),
        params=RetrievalParams(reranker_enabled=True),
    )
    assert captured == ["visibility beacon allowed"]
    assert [r["memory"]["id"] for r in results] == ["allowed"]


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("principal_lanes", [["general", "private"], ["private"]])
def test_binding_principal_and_caller_lanes_intersect_before_reranking(
    visibility_env, monkeypatch, lightmem, principal_lanes
):
    from lantai.retrieval import hybrid

    for memory_id, lane in (
        ("allowed", "general"),
        ("bound-only", "rule"),
        ("caller-only", "private"),
    ):
        seed_memory(visibility_env, memory_id, f"visibility beacon {memory_id}", lane=lane)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {"agent-a": ["general", "rule"]})
    captured = []

    def external_rerank(query, documents, top_k, **kwargs):
        captured.extend(documents)
        return [{"index": i, "document": doc, "score": 0.9} for i, doc in enumerate(documents)]

    monkeypatch.setattr(hybrid, "rerank", external_rerank)
    results = hybrid_search(
        "visibility beacon",
        lanes=["general", "rule", "private"],
        principal=Principal(user_id="default", agent_id="agent-a", allowed_lanes=principal_lanes),
        params=RetrievalParams(reranker_enabled=True),
    )
    expected = ["allowed"] if "general" in principal_lanes else []
    assert [row["memory"]["id"] for row in results] == expected
    assert captured == (["visibility beacon allowed"] if expected else [])


@pytest.mark.parametrize("lightmem", [False, True])
def test_namespace_is_exact_in_real_vector_and_fts_search(visibility_env, monkeypatch, lightmem):
    seed_memory(visibility_env, "work", namespace="work")
    seed_memory(visibility_env, "all", namespace="all")
    seed_memory(visibility_env, "padded", namespace=" work ")
    seed_memory(visibility_env, "eval", namespace="eval_fq")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    for namespace, expected in [("work", "work"), ("all", "all"), (" work ", "padded")]:
        results = hybrid_search("visibility beacon", namespace=namespace, use_rerank=False)
        assert [r["memory"]["id"] for r in results] == [expected]
    results = hybrid_search("visibility beacon", top_k=10, use_rerank=False)
    assert {r["memory"]["id"] for r in results} == {"work", "all", "padded", "eval"}
    assert hybrid_search("visibility beacon", namespace="missing", use_rerank=False) == []


@pytest.mark.parametrize("search", [search_fts, search_fts_bm25])
def test_fts_namespace_filters_before_limit(visibility_env, search):
    for index in range(4):
        seed_memory(visibility_env, f"outside-{index}", namespace="other", indexed=False)
    seed_memory(visibility_env, "inside", namespace="work", indexed=False)
    with visibility_env[0]() as session:
        rows = search(
            session.connection().connection.driver_connection,
            "visibility beacon",
            top_k=1,
            namespace="work",
        )
    ids = rows if search is search_fts else [row[0] for row in rows]
    assert ids == ["inside"]


@pytest.mark.parametrize("lightmem", [False, True])
def test_keyword_and_like_fallback_keep_namespace_before_limit(
    visibility_env, monkeypatch, lightmem
):
    for index in range(5):
        seed_memory(visibility_env, f"outside-{index}", "RX", namespace="other", indexed=False)
    seed_memory(visibility_env, "inside", "RX", indexed=False)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search(
        "RX",
        namespace="work",
        top_k=1,
        use_rerank=False,
        params=RetrievalParams(fts_recall_top_k=1, reranker_multiplier=1),
    )
    assert [r["memory"]["id"] for r in results] == ["inside"]


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("allowed", [None, [], ["fact"]])
def test_authorization_is_independent_of_admin_namespace_and_fallback(
    visibility_env, monkeypatch, lightmem, allowed
):
    seed_memory(visibility_env, "own", lane="fact", indexed=False)
    seed_memory(visibility_env, "lane", lane="rule", indexed=False)
    seed_memory(visibility_env, "space", namespace="other", lane="fact", indexed=False)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    results = hybrid_search(
        "visibility beacon",
        top_k=5,
        namespace="work",
        use_rerank=False,
        principal=Principal(role="admin", allowed_lanes=allowed),
    )
    expected = {"own", "lane"} if allowed is None else {"own"} if allowed else set()
    assert {r["memory"]["id"] for r in results} == expected


@pytest.mark.parametrize("lightmem", [False, True])
def test_namespace_filters_documents_before_external_reranking(
    visibility_env, monkeypatch, lightmem
):
    from lantai.retrieval import hybrid

    seed_memory(visibility_env, "inside", "visibility beacon inside")
    seed_memory(visibility_env, "outside", "visibility beacon outside", namespace="other")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    captured = []

    def external_rerank(query, documents, top_k, **kwargs):
        captured.extend(documents)
        return [{"index": i, "document": doc, "score": 0.9} for i, doc in enumerate(documents)]

    monkeypatch.setattr(hybrid, "rerank", external_rerank)
    results = hybrid_search(
        "visibility beacon", namespace="work", params=RetrievalParams(reranker_enabled=True)
    )
    assert captured == ["visibility beacon inside"]
    assert [r["memory"]["id"] for r in results] == ["inside"]


@pytest.mark.parametrize("value", ["", "  ", True, 1, [], {}])
def test_core_search_rejects_invalid_namespace_before_any_recall(value):
    with pytest.raises(ValueError, match="namespace"):
        hybrid_search("visibility beacon", namespace=value)


@pytest.mark.parametrize("lightmem", [False, True])
def test_remedy_cannot_relax_explicit_namespace(visibility_env, monkeypatch, lightmem):
    seed_memory(
        visibility_env,
        "outside-remedy",
        "Kubernetes生产集群中核心微服务容器重启策略统一配置为Always",
        indexed=False,
        namespace="other",
    )
    with visibility_env[0]() as session:
        sync_fts(session, "outside-remedy", None)
        session.commit()
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    query = "K8S微服务重启总是生效"
    assert hybrid_search(query, use_rerank=False) == []
    control = hybrid_search(query, use_rerank=False, enable_shiyi=True)
    assert [r["memory"]["id"] for r in control] == ["outside-remedy"]
    assert hybrid_search(query, namespace="work", use_rerank=False, enable_shiyi=True) == []


def _seed_remedy_memory(env, memory_id, **overrides):
    seed_memory(
        env,
        memory_id,
        "Kubernetes生产集群中核心微服务容器重启策略统一配置为Always",
        indexed=False,
        **overrides,
    )
    with env[0]() as session:
        sync_fts(session, memory_id, None)
        session.commit()


@pytest.mark.parametrize("lightmem", [False, True])
@pytest.mark.parametrize("role", ["user", "admin", "system"])
def test_remedy_preserves_principal_lane_authorization(visibility_env, monkeypatch, lightmem, role):
    _seed_remedy_memory(visibility_env, "allowed-remedy", lane="general")
    _seed_remedy_memory(visibility_env, "denied-remedy", lane="rule")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    principal = Principal(user_id="default", role=role, allowed_lanes=["general"])
    query = "K8S微服务重启总是生效"
    assert hybrid_search(query, principal=principal, use_rerank=False) == []
    results = hybrid_search(
        query, principal=principal, top_k=5, use_rerank=False, enable_shiyi=True
    )
    assert [r["memory"]["id"] for r in results] == ["allowed-remedy"]
    assert all(r["is_remedied"] for r in results)


@pytest.mark.parametrize("lightmem", [False, True])
def test_remedy_cannot_relax_additional_caller_lanes(visibility_env, monkeypatch, lightmem):
    _seed_remedy_memory(visibility_env, "general-remedy", lane="general")
    _seed_remedy_memory(visibility_env, "rule-remedy", lane="rule")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    principal = Principal(user_id="default", allowed_lanes=["general", "rule"])
    query = "K8S微服务重启总是生效"
    control = hybrid_search(
        query, principal=principal, top_k=5, use_rerank=False, enable_shiyi=True
    )
    assert {r["memory"]["id"] for r in control} == {"general-remedy", "rule-remedy"}
    assert (
        hybrid_search(
            query,
            principal=principal,
            lanes=["general"],
            use_rerank=False,
            enable_shiyi=True,
        )
        == []
    )


@pytest.mark.parametrize("lightmem", [False, True])
def test_remedy_rechecks_agent_and_lane_after_binding_expansion(
    visibility_env, monkeypatch, lightmem
):
    _seed_remedy_memory(visibility_env, "allowed-remedy", agent_id="agent-a")
    _seed_remedy_memory(visibility_env, "other-agent-remedy", agent_id="agent-b")
    _seed_remedy_memory(visibility_env, "other-lane-remedy", agent_id="agent-a", lane="rule")
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", lightmem)
    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {"agent-a": ["general", "rule"]})
    results = hybrid_search(
        "K8S微服务重启总是生效",
        principal=Principal(user_id="default", agent_id="agent-a", allowed_lanes=["general"]),
        top_k=5,
        use_rerank=False,
        enable_shiyi=True,
    )
    assert [r["memory"]["id"] for r in results] == ["allowed-remedy"]
    assert all(r["is_remedied"] for r in results)
