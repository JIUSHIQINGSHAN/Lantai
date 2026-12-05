"""第一阶段 LightMem 检索编排：真实 SQLite/FTS，外部模型边界才替身。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy.engine import URL
from sqlmodel import Session, SQLModel, create_engine

import lantai.storage.db as db_module
from lantai.core.auth import Principal
from lantai.core.settings import settings
from lantai.core.time import utcnow
from lantai.models.tables import FactAtomic, FactEntity, MemoryEdge, MemoryItem
from lantai.retrieval import hybrid
from lantai.retrieval.hybrid import RetrievalParams
from lantai.storage.fts import init_fts, sync_fts


@pytest.fixture
def lightmem_env(monkeypatch, tmp_path):
    engine = create_engine(
        URL.create("sqlite", database=str(tmp_path / "lightmem.sqlite")),
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    with engine.connect() as conn:
        init_fts(conn.connection.driver_connection)

    def session_factory() -> Session:
        return Session(engine)

    monkeypatch.setattr(db_module, "get_session", session_factory)
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", True)
    yield session_factory
    engine.dispose()


def _seed(
    session_factory: Mock,
    memory_id: str,
    content: str,
    *,
    lane: str = "general",
    domain: str = "user",
    shared_scope: str = "private",
    status: str = "active",
    user_id: str | None = None,
    tenant_id: str | None = None,
    agent_id: str | None = None,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> None:
    with session_factory() as session:
        memory = MemoryItem(
            id=memory_id,
            content=content,
            key=memory_id,
            memory_type="semantic",
            lane=lane,
            domain=domain,
            shared_scope=shared_scope,
            status=status,
            user_id=user_id,
            tenant_id=tenant_id,
            agent_id=agent_id,
            valid_from=valid_from,
            valid_to=valid_to,
        )
        session.add(memory)
        session.flush()
        sync_fts(session, memory_id, content)
        session.commit()


def _edge(
    session_factory: Mock,
    edge_id: str,
    source_memory_id: str,
    target_memory_id: str,
    *,
    user_id: str | None = None,
    confidence: float = 0.9,
) -> None:
    with session_factory() as session:
        session.add(
            MemoryEdge(
                id=edge_id,
                source_memory_id=source_memory_id,
                target_memory_id=target_memory_id,
                relation="supports",
                confidence=confidence,
                user_id=user_id,
            )
        )
        session.commit()


def test_lightmem_merges_hypotheses_dedupes_and_caps_before_one_rerank(lightmem_env, monkeypatch):
    for memory_id in ("a", "b", "c", "d", "e"):
        _seed(lightmem_env, memory_id, f"memory {memory_id}")

    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": ["alpha wording", "beta wording"],
            "temporal_hints": {},
        },
    )

    embed_call = Mock(
        side_effect=lambda queries, timeout=None: [
            [0.0] if query == "raw question" else [1.0] if query.startswith("alpha") else [2.0]
            for query in queries
        ]
    )

    def fake_embed(queries, timeout=None):
        return embed_call(queries, timeout=timeout)

    class FakeVectorStore:
        def search(self, query_embedding, top_k, filters=None):
            ids = (
                ["a", "b"]
                if query_embedding == [0.0]
                else ["a", "b", "c"]
                if query_embedding == [1.0]
                else ["b", "d", "e"]
            )
            return [{"id": memory_id, "distance": 0.1} for memory_id in ids]

    monkeypatch.setattr(hybrid, "embed", fake_embed)

    vector_store = FakeVectorStore()
    vector_calls = Mock(wraps=vector_store.search)
    monkeypatch.setattr(vector_store, "search", vector_calls)
    monkeypatch.setattr(hybrid, "get_vector_store", lambda: vector_store)

    def rerank_response(query, documents, top_k, timeout=None):
        return [
            {"index": documents.index("memory a"), "score": 0.99, "document": "memory a"},
            {"index": documents.index("memory b"), "score": 0.98, "document": "memory b"},
        ]

    rerank_call = Mock(side_effect=rerank_response)
    monkeypatch.setattr(hybrid, "rerank", rerank_call)

    results = hybrid.hybrid_search(
        "raw question",
        top_k=2,
        use_rerank=True,
        params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
    )

    assert results, "expected the real retrieval path to hydrate vector candidates"
    embed_call.assert_called_once()
    assert vector_calls.call_count == 3
    rerank_call.assert_called_once()
    query, documents, requested_k = rerank_call.call_args.args[:3]
    assert query == "raw question"
    assert requested_k == 2
    assert len(documents) == 4  # strict 2K cap after cross-hypothesis dedupe
    assert len(set(documents)) == 4
    assert [item["memory"]["id"] for item in results] == ["a", "b"]


def test_lightmem_plan_failure_searches_original_query(lightmem_env, monkeypatch):
    _seed(lightmem_env, "original", "original query memory")

    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": [query],
            "temporal_hints": {},
        },
    )

    seen_queries = []

    def fake_embed(queries, timeout=None):
        seen_queries.extend(queries)
        return [[1.0]]

    class FakeVectorStore:
        def search(self, query_embedding, top_k, filters=None):
            return [{"id": "original", "distance": 0.1}]

    monkeypatch.setattr(hybrid, "embed", fake_embed)
    monkeypatch.setattr(hybrid, "get_vector_store", lambda: FakeVectorStore())
    monkeypatch.setattr(hybrid, "rerank", lambda *args, **kwargs: [])

    results = hybrid.hybrid_search("original query", top_k=1, use_rerank=True)

    assert seen_queries == ["original query"]
    assert results[0]["memory"]["id"] == "original"


def test_lightmem_disabled_keeps_legacy_path(lightmem_env, monkeypatch):
    monkeypatch.setattr(settings, "LIGHTMEM_SEARCH_ENABLED", False)
    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("plan must be skipped")),
    )
    monkeypatch.setattr(hybrid, "get_vector_store", lambda: None)

    assert hybrid.hybrid_search("no lightmem", top_k=1, use_rerank=False) == []


def test_lightmem_uses_real_fts_for_a_hypothesis_only_recall(lightmem_env, monkeypatch):
    _seed(lightmem_env, "fts-target", "目标关键词记忆记录了检索配置。")
    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": ["检索配置目标关键词"],
        },
    )
    monkeypatch.setattr(hybrid, "embed", lambda queries, timeout=None: [[0.0] for _ in queries])

    class EmptyVectorStore:
        def search(self, query_embedding, top_k, filters=None):
            return []

    monkeypatch.setattr(hybrid, "get_vector_store", lambda: EmptyVectorStore())
    monkeypatch.setattr(hybrid, "rerank", lambda query, documents, top_k, timeout=None: [])

    results = hybrid.hybrid_search(
        "完全无关的问题",
        top_k=2,
        use_rerank=True,
        params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
    )

    assert [item["memory"]["id"] for item in results] == ["fts-target"]


def test_lightmem_preserves_lane_and_as_of_filters(lightmem_env, monkeypatch):
    _seed(
        lightmem_env,
        "in-scope-old",
        "检索超时设置为旧值。",
        lane="fact",
        valid_from=datetime(2025, 1, 1, tzinfo=UTC),
        valid_to=datetime(2025, 6, 1, tzinfo=UTC),
    )
    _seed(
        lightmem_env,
        "future-fact",
        "检索超时设置为未来值。",
        lane="fact",
        valid_from=datetime(2025, 6, 1, tzinfo=UTC),
    )
    _seed(
        lightmem_env,
        "wrong-lane",
        "检索超时设置为其他分类值。",
        lane="rule",
        valid_from=datetime(2025, 1, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": ["查检索超时设置"],
        },
    )
    monkeypatch.setattr(hybrid, "embed", lambda queries, timeout=None: [[0.0] for _ in queries])

    class AllVectorStore:
        def search(self, query_embedding, top_k, filters=None):
            return [
                {"id": memory_id, "distance": 0.1}
                for memory_id in ("in-scope-old", "future-fact", "wrong-lane")
            ]

    monkeypatch.setattr(hybrid, "get_vector_store", lambda: AllVectorStore())

    results = hybrid.hybrid_search(
        "检索超时",
        top_k=3,
        lanes=["fact"],
        as_of=datetime(2025, 3, 1, tzinfo=UTC),
        use_rerank=False,
        params=RetrievalParams.from_overrides({"TEMPORAL_ASOF_STRICT": True}),
    )

    assert [item["memory"]["id"] for item in results] == ["in-scope-old"]


def test_lightmem_keeps_superseding_memory_ahead_after_rerank(lightmem_env, monkeypatch):
    _seed(lightmem_env, "old-value", "旧值检索配置为 2 秒。")
    _seed(lightmem_env, "new-value", "新值检索配置为 3 秒。")
    with lightmem_env() as session:
        session.add(
            MemoryEdge(
                id="new-supersedes-old",
                source_memory_id="new-value",
                target_memory_id="old-value",
                relation="supersedes",
            )
        )
        session.commit()

    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": [query],
        },
    )
    monkeypatch.setattr(hybrid, "embed", lambda queries, timeout=None: [[0.0] for _ in queries])

    class AllVectorStore:
        def search(self, query_embedding, top_k, filters=None):
            return [{"id": "old-value", "distance": 0.1}, {"id": "new-value", "distance": 0.2}]

    monkeypatch.setattr(hybrid, "get_vector_store", lambda: AllVectorStore())
    monkeypatch.setattr(
        hybrid,
        "rerank",
        lambda query, documents, top_k, timeout=None: [
            {
                "index": next(i for i, doc in enumerate(documents) if doc.startswith("旧值")),
                "document": next(doc for doc in documents if doc.startswith("旧值")),
                "score": 0.99,
            },
            {
                "index": next(i for i, doc in enumerate(documents) if doc.startswith("新值")),
                "document": next(doc for doc in documents if doc.startswith("新值")),
                "score": 0.90,
            },
        ],
    )

    results = hybrid.hybrid_search(
        "检索配置是多少",
        top_k=2,
        use_rerank=True,
        params=RetrievalParams.from_overrides(
            {"RERANKER_ENABLED": True, "SUPERSEDES_ORDERING_ENABLED": True}
        ),
    )

    assert [item["memory"]["id"] for item in results] == ["new-value", "old-value"]


def test_lightmem_attaches_real_atomic_facts(lightmem_env, monkeypatch):
    _seed(lightmem_env, "fact-source", "张三的工作履历记录。")
    with lightmem_env() as session:
        session.add(
            FactAtomic(
                id="fact-zhang-san",
                statement="张三在星光科技担任 CTO",
                predicate="position",
                object="CTO",
                confidence=0.95,
                source_memory_id="fact-source",
            )
        )
        session.add(FactEntity(fact_id="fact-zhang-san", entity_name="张三", role="subject"))
        session.commit()

    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": [query],
        },
    )
    monkeypatch.setattr(hybrid, "embed", lambda queries, timeout=None: [[0.0] for _ in queries])

    class SourceVectorStore:
        def search(self, query_embedding, top_k, filters=None):
            return [{"id": "fact-source", "distance": 0.1}]

    monkeypatch.setattr(hybrid, "get_vector_store", lambda: SourceVectorStore())

    results = hybrid.hybrid_search("张三", top_k=1, use_rerank=False)

    assert results[0]["memory"]["id"] == "fact-source"
    assert results[0]["atomic_facts"][0]["id"] == "fact-zhang-san"


def _stub_single_hypothesis(monkeypatch, *, vector_ids: list[str], captured: list[str]):
    monkeypatch.setattr(
        hybrid,
        "build_query_plan",
        lambda query, timeout=None: {
            "intent": "fact_lookup",
            "candidate_n": 2,
            "hypotheses": [query],
        },
    )
    monkeypatch.setattr(hybrid, "embed", lambda queries, timeout=None: [[0.0] for _ in queries])

    class VectorStore:
        def search(self, query_embedding, top_k, filters=None):
            return [{"id": memory_id, "distance": 0.1} for memory_id in vector_ids]

    monkeypatch.setattr(hybrid, "get_vector_store", lambda: VectorStore())

    def rerank(query, documents, top_k, timeout=None):
        captured.extend(documents)
        return [
            {"index": index, "document": document, "score": 1.0 - index / 100}
            for index, document in enumerate(documents[:top_k])
        ]

    monkeypatch.setattr(hybrid, "rerank", rerank)


def test_lightmem_graph_adds_one_hop_but_not_two_hop(lightmem_env, monkeypatch):
    _seed(lightmem_env, "graph-seed", "种子")
    _seed(lightmem_env, "graph-neighbor", "一跳邻居")
    _seed(lightmem_env, "graph-far", "二跳邻居")
    _edge(lightmem_env, "edge-seed-neighbor", "graph-seed", "graph-neighbor")
    _edge(lightmem_env, "edge-neighbor-far", "graph-neighbor", "graph-far")
    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", True)
    captured: list[str] = []
    _stub_single_hypothesis(monkeypatch, vector_ids=["graph-seed"], captured=captured)

    hybrid.hybrid_search(
        "种子",
        top_k=3,
        use_rerank=True,
        params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
    )

    assert "种子" in captured
    assert "一跳邻居" in captured
    assert "二跳邻居" not in captured


def test_one_hop_neighbor_ids_direct_smoke(lightmem_env):
    from lantai.retrieval.graph_retriever import one_hop_neighbor_ids

    _seed(lightmem_env, "direct-seed", "种子")
    _seed(lightmem_env, "direct-neighbor", "一跳邻居")
    _seed(lightmem_env, "direct-far", "二跳邻居")
    _edge(lightmem_env, "edge-direct", "direct-seed", "direct-neighbor")
    _edge(lightmem_env, "edge-direct-far", "direct-neighbor", "direct-far")

    with lightmem_env() as session:
        links = one_hop_neighbor_ids(["direct-seed"], session=session, max_neighbors=10)

    assert [link["memory_id"] for link in links] == ["direct-neighbor"]
    assert links[0]["via_memory_id"] == "direct-seed"


def test_lightmem_graph_scope_and_temporal_filters_match_main_search(lightmem_env, monkeypatch):
    principal = Principal(user_id="u1", tenant_id="t1", agent_id="a1")
    common = {"user_id": "u1", "tenant_id": "t1", "agent_id": "a1", "lane": "fact"}
    _seed(lightmem_env, "scope-seed", "种子", **common)
    _seed(lightmem_env, "scope-ok", "合格邻居", **common)
    _seed(lightmem_env, "scope-user", "跨用户邻居", **{**common, "user_id": "u2"})
    _seed(lightmem_env, "scope-tenant", "跨租户邻居", **{**common, "tenant_id": "t2"})
    _seed(lightmem_env, "scope-agent", "跨代理邻居", **{**common, "agent_id": "a2"})
    _seed(lightmem_env, "scope-domain", "跨域邻居", **{**common, "domain": "session"})
    _seed(lightmem_env, "scope-lane", "跨泳道邻居", **{**common, "lane": "rule"})
    _seed(
        lightmem_env,
        "scope-shared",
        "共享域邻居",
        **{**common, "shared_scope": "swarm_shared"},
    )
    _seed(lightmem_env, "scope-archived", "归档邻居", **{**common, "status": "archived"})
    _seed(
        lightmem_env,
        "scope-expired",
        "过期邻居",
        **common,
        valid_from=datetime(2025, 1, 1, tzinfo=UTC),
        valid_to=datetime(2025, 2, 1, tzinfo=UTC),
    )
    _seed(
        lightmem_env,
        "scope-future",
        "未来邻居",
        **common,
        valid_from=datetime(2025, 4, 1, tzinfo=UTC),
    )
    for name in (
        "scope-ok",
        "scope-user",
        "scope-tenant",
        "scope-agent",
        "scope-domain",
        "scope-lane",
        "scope-shared",
        "scope-archived",
        "scope-expired",
        "scope-future",
    ):
        _edge(lightmem_env, f"edge-{name}", "scope-seed", name, user_id="u1")

    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", True)
    captured: list[str] = []
    _stub_single_hypothesis(monkeypatch, vector_ids=["scope-seed"], captured=captured)

    hybrid.hybrid_search(
        "种子",
        top_k=5,
        lanes=["fact"],
        domain="user",
        shared_scope="private",
        as_of=datetime(2025, 3, 1, tzinfo=UTC),
        use_rerank=True,
        params=RetrievalParams.from_overrides(
            {"RERANKER_ENABLED": True, "TEMPORAL_ASOF_STRICT": True}
        ),
        principal=principal,
    )

    assert set(captured) == {"种子", "合格邻居"}


def test_lightmem_graph_ignores_edges_owned_by_another_user(lightmem_env, monkeypatch):
    _seed(lightmem_env, "edge-seed", "种子", user_id="u1")
    _seed(lightmem_env, "edge-neighbor", "不可见边邻居", user_id="u1")
    _edge(lightmem_env, "edge-cross-owner", "edge-seed", "edge-neighbor", user_id="u2")
    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", True)
    captured: list[str] = []
    _stub_single_hypothesis(monkeypatch, vector_ids=["edge-seed"], captured=captured)

    hybrid.hybrid_search(
        "种子",
        top_k=2,
        use_rerank=True,
        params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
        principal=Principal(user_id="u1"),
    )

    assert "不可见边邻居" not in captured


def test_lightmem_graph_is_disabled_by_default(lightmem_env, monkeypatch):
    _seed(lightmem_env, "off-seed", "种子")
    _seed(lightmem_env, "off-neighbor", "默认关闭邻居")
    _edge(lightmem_env, "edge-off", "off-seed", "off-neighbor")
    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", False)
    captured: list[str] = []
    _stub_single_hypothesis(monkeypatch, vector_ids=["off-seed"], captured=captured)

    hybrid.hybrid_search(
        "种子",
        top_k=2,
        use_rerank=True,
        params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
    )

    assert "默认关闭邻居" not in captured


def test_lightmem_graph_wp1_checks_namespace_and_relationship_scope(lightmem_env, monkeypatch):
    owner = {"user_id": "u1", "tenant_id": "t1", "agent_id": "a1"}
    contents = {
        "wp1-seed": "种子",
        "wp1-allowed": "合格图候选",
        "wp1-other-space": "跨空间图候选",
        "wp1-other-tenant-edge": "异租户关系候选",
        "wp1-other-agent-edge": "异代理关系候选",
        "wp1-late-edge": "晚创建关系候选",
    }
    for memory_id, content in contents.items():
        _seed(lightmem_env, memory_id, content, **owner)
    with lightmem_env() as session:
        for memory_id in contents:
            memory = session.get(MemoryItem, memory_id)
            memory.namespace = "other" if memory_id == "wp1-other-space" else "work"
            memory.created_at = datetime(2026, 1, 1, tzinfo=UTC)
            session.add(memory)
        for memory_id in contents:
            if memory_id == "wp1-seed":
                continue
            session.add(
                MemoryEdge(
                    id=f"wp1-edge-{memory_id}",
                    source_memory_id="wp1-seed",
                    target_memory_id=memory_id,
                    relation="supports",
                    confidence=0.9,
                    user_id="u1",
                    tenant_id="t2" if memory_id == "wp1-other-tenant-edge" else "t1",
                    agent_id="a2" if memory_id == "wp1-other-agent-edge" else "a1",
                    created_at=datetime(2026, 7, 3, tzinfo=UTC)
                    if memory_id == "wp1-late-edge"
                    else datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
        session.commit()

    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", True)
    captured: list[str] = []
    _stub_single_hypothesis(monkeypatch, vector_ids=["wp1-seed"], captured=captured)

    hybrid.hybrid_search(
        "种子",
        top_k=3,
        namespace="work",
        as_of_recorded="2026-07-02T00:00:00Z",
        principal=Principal(**owner),
        params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
    )

    assert set(captured) == {"种子", "合格图候选"}


@pytest.mark.parametrize("echo_enabled", [False, True])
def test_lightmem_graph_applies_session_echo_window_before_rerank(
    lightmem_env, monkeypatch, echo_enabled
):
    now = utcnow()
    contents = {
        "echo-seed": "echo seed",
        "echo-recent": "recent same session echo",
        "echo-older": "older same session evidence",
    }
    for memory_id, content in contents.items():
        _seed(lightmem_env, memory_id, content)
    with lightmem_env() as session:
        for memory_id in ("echo-recent", "echo-older"):
            item = session.get(MemoryItem, memory_id)
            item.session_id = "echo-session"
            item.created_at = now if memory_id == "echo-recent" else now - timedelta(hours=1)
            session.add(item)
        session.commit()
    _edge(lightmem_env, "echo-recent-edge", "echo-seed", "echo-recent")
    _edge(lightmem_env, "echo-older-edge", "echo-seed", "echo-older")
    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", True)
    captured = []
    _stub_single_hypothesis(monkeypatch, vector_ids=["echo-seed"], captured=captured)

    results = hybrid.hybrid_search(
        "echo seed",
        top_k=3,
        principal=Principal(user_id="default", session_id="echo-session"),
        params=RetrievalParams(
            reranker_enabled=True, echo_suppress_enabled=echo_enabled, echo_suppress_window=900
        ),
    )

    expected = {"echo-seed", "echo-older"}
    if not echo_enabled:
        expected.add("echo-recent")
    assert {row["memory"]["id"] for row in results} == expected
    assert set(captured) == {contents[memory_id] for memory_id in expected}
