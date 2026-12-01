"""同袍·多智能体记忆联邦分级存储与公共知识殿堂冒烟测试 (Ticket 01)

基于真实 in-memory SQLite，不使用 mock。
遵循 ADR-0058（同袍）设计决策：
1. MemoryItem 新增 shared_scope 字段（默认 "private"，支持 "swarm_shared"）；
2. 数据库迁移链 v35 增量迁移支持；
3. 多 Agent 检索硬隔离：
   - Agent A 的 private 记忆，Agent B 无法检索；
   - Agent A 的 swarm_shared 记忆，Agent B 正常召回共享；
   - 跨租户物理隔离防线：异租户 Agent 无法跨租户读取 swarm_shared 记忆；
4. REST API 与 MCP 工具支持 shared_scope 读写透传。
"""

import pytest
from fastapi.testclient import TestClient

from lantai.api.app import app
from lantai.core.acl import Principal
from lantai.models.schemas import AddMemoryReq
from lantai.models.tables import MemoryItem
from lantai.retrieval.hybrid import hybrid_search
from lantai.services.memory_service import add_memory


def _agent_principal(
    agent_id: str,
    user_id: str = "u1",
    tenant_id: str = "t1",
    federation_id: str | None = None,
) -> Principal:
    return Principal(
        user_id=user_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        federation_id=federation_id,
        role="user",
        allowed_lanes=["general", "fact", "rule"],
    )


def test_memory_item_shared_scope_default_and_persistence(param_env):
    """验证 MemoryItem 对 shared_scope 字段的定义与持久化"""
    session_factory, _ = param_env
    with session_factory() as s:
        m1 = MemoryItem(
            id="mem_priv_01",
            content="Agent A 的私有密钥与独立执行状态",
            user_id="u1",
            agent_id="agent-A",
            shared_scope="private",
            lane="fact",
        )
        m2 = MemoryItem(
            id="mem_shared_01",
            content="Swarm 集群公共规约：所有子智能体遵守宁 miss 不脏写原则",
            user_id="u1",
            agent_id="agent-A",
            shared_scope="swarm_shared",
            lane="rule",
        )
        s.add_all([m1, m2])
        s.commit()

        # 读取验证
        ret_m1 = s.get(MemoryItem, "mem_priv_01")
        assert ret_m1 is not None
        assert ret_m1.shared_scope == "private"

        ret_m2 = s.get(MemoryItem, "mem_shared_01")
        assert ret_m2 is not None
        assert ret_m2.shared_scope == "swarm_shared"


def test_federated_hybrid_search_agent_isolation_and_sharing(param_env):
    """验证 hybrid_search 在同袍机制下的私有隔离与公共知识共享"""
    session_factory, _ = param_env

    p_agent_a = _agent_principal("agent-A", user_id="user-1", tenant_id="tenant-1")
    p_agent_b = _agent_principal("agent-B", user_id="user-1", tenant_id="tenant-1")
    p_agent_c_other_tenant = _agent_principal("agent-C", user_id="user-2", tenant_id="tenant-2")

    with session_factory() as s:
        # 种子 1：Agent A 的私有记忆
        m_a_priv = MemoryItem(
            id="mem_a_priv",
            content="Agent A 独占任务中间计算状态缓存",
            user_id="user-1",
            tenant_id="tenant-1",
            agent_id="agent-A",
            shared_scope="private",
            lane="fact",
            decay_score=1.0,
        )
        # 种子 2：Agent A 贡献的公共知识殿堂记忆
        m_a_shared = MemoryItem(
            id="mem_a_shared",
            content="Swarm 协作法门：数据同步前需调用勘合原子锁进行一致性校验",
            user_id="user-1",
            tenant_id="tenant-1",
            agent_id="agent-A",
            shared_scope="swarm_shared",
            lane="rule",
            decay_score=1.0,
        )
        s.add_all([m_a_priv, m_a_shared])
        s.commit()

        from lantai.storage.fts import sync_fts

        sync_fts(s, m_a_priv.id, m_a_priv.content)
        sync_fts(s, m_a_shared.id, m_a_shared.content)
        s.commit()

        # 1. Agent A 检索：应同时召回自身私有记忆与公共记忆
        res_a = hybrid_search("任务中间状态 协作法门", session=s, principal=p_agent_a)
        ids_a = [m.get("id") or m.get("memory", {}).get("id") for m in res_a]
        assert "mem_a_priv" in ids_a
        assert "mem_a_shared" in ids_a

        # 2. Agent B 检索：只能召回公共记忆 mem_a_shared，严格隔离 mem_a_priv
        res_b = hybrid_search("任务中间状态 协作法门", session=s, principal=p_agent_b)
        ids_b = [m.get("id") or m.get("memory", {}).get("id") for m in res_b]
        assert "mem_a_shared" in ids_b
        assert "mem_a_priv" not in ids_b

        # 3. 跨租户 Agent C 检索：即使是 swarm_shared 也被租户边界阻断
        res_c = hybrid_search("任务中间状态 协作法门", session=s, principal=p_agent_c_other_tenant)
        ids_c = [m.get("id") or m.get("memory", {}).get("id") for m in res_c]
        assert "mem_a_priv" not in ids_c
        assert "mem_a_shared" not in ids_c

        # 4. 指定 shared_scope="swarm_shared" 检索
        res_shared_only = hybrid_search(
            "任务 协作法门", session=s, principal=p_agent_a, shared_scope="swarm_shared"
        )
        ids_shared_only = [m.get("id") or m.get("memory", {}).get("id") for m in res_shared_only]
        assert "mem_a_shared" in ids_shared_only
        assert "mem_a_priv" not in ids_shared_only


def test_hybrid_search_isolates_federations_and_preserves_legacy_shared_rows(
    param_env, monkeypatch
):
    session_factory, _ = param_env
    principal_a = _agent_principal(
        "agent-a", user_id="user-1", tenant_id="tenant-1", federation_id="fed-a"
    )
    principal_b = _agent_principal(
        "agent-b", user_id="user-1", tenant_id="tenant-1", federation_id="fed-b"
    )
    principal_without_federation = _agent_principal(
        "agent-c", user_id="user-1", tenant_id="tenant-1"
    )

    rows = [
        MemoryItem(
            id="mem_fed_a_shared",
            content="federation common shared protocol alpha",
            user_id="user-1",
            tenant_id="tenant-1",
            agent_id="agent-a",
            federation_id="fed-a",
            shared_scope="swarm_shared",
            lane="rule",
            decay_score=1.0,
        ),
        MemoryItem(
            id="mem_fed_b_shared",
            content="federation common shared protocol beta",
            user_id="user-1",
            tenant_id="tenant-1",
            agent_id="agent-b",
            federation_id="fed-b",
            shared_scope="swarm_shared",
            lane="rule",
            decay_score=1.0,
        ),
        MemoryItem(
            id="mem_legacy_shared",
            content="federation common shared protocol legacy",
            user_id="user-1",
            tenant_id="tenant-1",
            shared_scope="swarm_shared",
            lane="rule",
            decay_score=1.0,
        ),
    ]

    with session_factory() as session:
        session.add_all(rows)
        session.commit()
        from lantai.storage.fts import search_fts, search_fts_bm25, sync_fts

        for row in rows:
            sync_fts(session, row.id, row.content)
        session.commit()

        from lantai.retrieval import hybrid as hybrid_module

        class CandidateVectorStore:
            def search(self, *_args, **_kwargs):
                return [{"id": row.id, "distance": 0.1} for row in rows]

        def unavailable_embedding(_queries):
            raise RuntimeError("force keyword fallback")

        with monkeypatch.context() as patch:
            patch.setattr(hybrid_module, "get_vector_store", lambda: CandidateVectorStore())
            ids_a = {
                result.get("id") or result.get("memory", {}).get("id")
                for result in hybrid_search(
                    "common shared protocol",
                    session=session,
                    principal=principal_a,
                    use_rerank=False,
                )
            }
            ids_b = {
                result.get("id") or result.get("memory", {}).get("id")
                for result in hybrid_search(
                    "common shared protocol",
                    session=session,
                    principal=principal_b,
                    use_rerank=False,
                )
            }
            ids_without_federation = {
                result.get("id") or result.get("memory", {}).get("id")
                for result in hybrid_search(
                    "common shared protocol",
                    session=session,
                    principal=principal_without_federation,
                    use_rerank=False,
                )
            }
            legacy_ids = {
                result.get("id") or result.get("memory", {}).get("id")
                for result in hybrid_search(
                    "common shared protocol",
                    session=session,
                    principal=principal_a,
                    use_rerank=False,
                )
            }
            raw_conn = session.connection().connection.driver_connection
            fts_a_ids = set(search_fts(raw_conn, "common shared protocol", principal=principal_a))
            fts_without_federation_ids = set(
                search_fts(
                    raw_conn, "common shared protocol", principal=principal_without_federation
                )
            )
            bm25_a_ids = {
                memory_id
                for memory_id, _score in search_fts_bm25(
                    raw_conn, "common shared protocol", principal=principal_a
                )
            }
            bm25_without_federation_ids = {
                memory_id
                for memory_id, _score in search_fts_bm25(
                    raw_conn, "common shared protocol", principal=principal_without_federation
                )
            }

            patch.setattr(hybrid_module, "embed", unavailable_embedding)
            fallback_without_federation_ids = {
                result.get("id") or result.get("memory", {}).get("id")
                for result in hybrid_search(
                    "common shared protocol",
                    session=session,
                    principal=principal_without_federation,
                    use_rerank=False,
                )
            }

    assert "mem_fed_a_shared" in ids_a
    assert "mem_fed_b_shared" not in ids_a
    assert "mem_fed_b_shared" in ids_b
    assert "mem_fed_a_shared" not in ids_b
    assert "mem_fed_a_shared" not in ids_without_federation
    assert "mem_legacy_shared" in legacy_ids
    assert "mem_fed_a_shared" in fts_a_ids
    assert "mem_fed_b_shared" not in fts_a_ids
    assert "mem_fed_a_shared" not in fts_without_federation_ids
    assert "mem_fed_a_shared" in bm25_a_ids
    assert "mem_fed_b_shared" not in bm25_a_ids
    assert "mem_fed_a_shared" not in bm25_without_federation_ids
    assert "mem_fed_a_shared" not in fallback_without_federation_ids


def test_shiyi_remedy_preserves_federation_isolation(param_env):
    """零召回补偿也必须拒绝同租户其他联邦的公共记忆。"""
    session_factory, _ = param_env
    principal_a = _agent_principal(
        "agent-a", user_id="user-1", tenant_id="tenant-1", federation_id="fed-a"
    )

    with session_factory() as session:
        session.add_all(
            [
                MemoryItem(
                    id="mem_shiyi_fed_a",
                    content="federation isolation marker shared knowledge",
                    user_id="user-1",
                    tenant_id="tenant-1",
                    agent_id="agent-a",
                    federation_id="fed-a",
                    shared_scope="swarm_shared",
                    lane="rule",
                    decay_score=1.0,
                ),
                MemoryItem(
                    id="mem_shiyi_fed_b",
                    content="federation isolation marker shared knowledge",
                    user_id="user-1",
                    tenant_id="tenant-1",
                    agent_id="agent-b",
                    federation_id="fed-b",
                    shared_scope="swarm_shared",
                    lane="rule",
                    decay_score=1.0,
                ),
                MemoryItem(
                    id="mem_shiyi_legacy_shared",
                    content="federation isolation marker shared knowledge",
                    user_id="user-1",
                    tenant_id="tenant-1",
                    shared_scope="swarm_shared",
                    lane="rule",
                    decay_score=1.0,
                ),
            ]
        )
        session.commit()

        from lantai.cognition.shiyi import ShiyiEngine

        results = ShiyiEngine(session=session, principal=principal_a).remedy_search_pipeline(
            "federation isolation marker", limit=10
        )

    result_ids = {item["memory"]["id"] for item in results}
    assert result_ids == {"mem_shiyi_fed_a", "mem_shiyi_legacy_shared"}


@pytest.mark.parametrize("recall_name", ["search_fts", "search_fts_bm25"])
def test_direct_fts_none_principal_excludes_bound_federations(param_env, recall_name):
    """无身份直调只保留旧行的不过滤契约，不能继承联邦成员权限。"""
    from lantai.storage import fts

    session_factory, _ = param_env
    with session_factory() as session:
        for memory_id, federation_id, shared_scope in [
            ("bound_shared", "fed-a", "swarm_shared"),
            ("bound_private", "fed-a", "private"),
            ("legacy_shared", None, "swarm_shared"),
            ("legacy_private", None, "private"),
        ]:
            row = MemoryItem(
                id=memory_id,
                content="联邦检索隔离验真规约",
                user_id="user-1",
                tenant_id="tenant-1",
                agent_id="agent-a",
                federation_id=federation_id,
                shared_scope=shared_scope,
                lane="rule",
            )
            session.add(row)
            session.flush()
            fts.sync_fts(session, row.id, row.content)
        session.commit()
        results = getattr(fts, recall_name)(
            session.connection().connection.driver_connection,
            "检索隔离验真规约",
            principal=None,
        )
        ids = {result[0] if isinstance(result, tuple) else result for result in results}
        assert ids == {"legacy_shared", "legacy_private"}


@pytest.mark.parametrize(
    "recall_name",
    ["hybrid_vector", "hybrid_keyword", "hybrid_like", "search_fts", "search_fts_bm25"],
)
@pytest.mark.parametrize(
    "identity, expected_ids",
    [
        pytest.param(
            ("tenant-1", "user-1", "agent-a", "fed-a"),
            {"bound_shared", "bound_private", "legacy_shared", "legacy_private"},
            id="member",
        ),
        pytest.param(
            ("tenant-1", "user-1", "agent-b", "fed-a"),
            {"bound_shared", "bound_peer_private", "legacy_shared", "legacy_peer_private"},
            id="peer-member",
        ),
        pytest.param(
            ("tenant-1", "user-1", "agent-b", "fed-b"),
            {"other_federation", "legacy_shared", "legacy_peer_private"},
            id="other-federation",
        ),
        pytest.param(
            ("tenant-1", "user-2", "agent-a", "fed-a"),
            {"other_user"},
            id="other-user",
        ),
        pytest.param(
            ("tenant-2", "user-1", "agent-a", "fed-a"),
            {"other_tenant"},
            id="other-tenant",
        ),
        pytest.param(
            ("tenant-1", "user-1", "agent-a", None),
            {"legacy_shared", "legacy_private"},
            id="no-federation",
        ),
        pytest.param(
            (None, "user-1", "agent-a", "fed-a"),
            {"legacy_shared", "legacy_private"},
            id="missing-tenant",
        ),
        pytest.param(
            ("", "user-1", "agent-a", "fed-a"),
            {"legacy_shared", "legacy_private"},
            id="empty-tenant",
        ),
        pytest.param(("tenant-1", None, "agent-a", "fed-a"), set(), id="missing-user"),
        pytest.param(("tenant-1", "", "agent-a", "fed-a"), set(), id="empty-user"),
        pytest.param(None, set(), id="none-principal"),
    ],
)
def test_federation_recall_requires_matching_tenant_user_and_federation(
    param_env, monkeypatch, recall_name, identity, expected_ids
):
    """绑定行严格核验三元归属；NULL 联邦旧行继续沿用原 Agent/属主契约。"""
    from lantai.retrieval import hybrid as hybrid_module
    from lantai.storage import fts

    principal = (
        None
        if identity is None
        else Principal(
            tenant_id=identity[0],
            user_id=identity[1],
            agent_id=identity[2],
            federation_id=identity[3],
        )
    )
    seed_specs = [
        ("bound_shared", "tenant-1", "user-1", "agent-a", "fed-a", "swarm_shared"),
        ("bound_private", "tenant-1", "user-1", "agent-a", "fed-a", "private"),
        ("bound_peer_private", "tenant-1", "user-1", "agent-b", "fed-a", "private"),
        ("other_federation", "tenant-1", "user-1", "agent-b", "fed-b", "swarm_shared"),
        ("other_user", "tenant-1", "user-2", "agent-a", "fed-a", "swarm_shared"),
        ("other_tenant", "tenant-2", "user-1", "agent-a", "fed-a", "swarm_shared"),
        ("bound_null_user", "tenant-1", None, "agent-a", "fed-a", "swarm_shared"),
        ("bound_null_tenant", None, "user-1", "agent-a", "fed-a", "swarm_shared"),
        ("bound_default_user", "tenant-1", "default", "agent-a", "fed-a", "swarm_shared"),
        ("legacy_shared", "tenant-1", "user-1", "agent-a", None, "swarm_shared"),
        ("legacy_private", "tenant-1", "user-1", "agent-a", None, "private"),
        ("legacy_peer_private", "tenant-1", "user-1", "agent-b", None, "private"),
        ("legacy_null", None, None, None, None, "private"),
    ]
    session_factory, _ = param_env
    with session_factory() as session:
        for memory_id, tenant_id, user_id, agent_id, federation_id, shared_scope in seed_specs:
            row = MemoryItem(
                id=memory_id,
                content=f"联邦检索隔离验真规约 {memory_id}",
                tenant_id=tenant_id,
                user_id=user_id,
                agent_id=agent_id,
                federation_id=federation_id,
                shared_scope=shared_scope,
                lane="rule",
                decay_score=1.0,
            )
            session.add(row)
            session.flush()
            fts.sync_fts(session, row.id, row.content)
        session.commit()

        if recall_name in ("search_fts", "search_fts_bm25"):
            results = getattr(fts, recall_name)(
                session.connection().connection.driver_connection,
                "检索隔离验真规约",
                top_k=50,
                principal=principal,
            )
            ids = {result[0] if isinstance(result, tuple) else result for result in results}
            if principal is None:
                expected_ids = {"legacy_shared", "legacy_private", "legacy_peer_private"}
        else:

            class CandidateVectorStore:
                def search(self, *_args, **_kwargs):
                    # 故意提供所有跨域候选，验证真实 SQLite 回表的最终权限闸门。
                    return [{"id": spec[0], "distance": 0.1} for spec in seed_specs]

            def unavailable_embedding(_queries):
                raise RuntimeError("force keyword fallback")

            with monkeypatch.context() as patch:
                patch.setattr(hybrid_module, "get_vector_store", lambda: CandidateVectorStore())
                if recall_name != "hybrid_vector":
                    patch.setattr(hybrid_module, "embed", unavailable_embedding)
                query = {
                    "hybrid_vector": "向量候选专用探针",
                    "hybrid_keyword": "检索隔离验真规约",
                    "hybrid_like": "验真",
                }[recall_name]
                results, trace = hybrid_search(
                    query,
                    top_k=50,
                    session=session,
                    principal=principal,
                    use_rerank=False,
                    trace=True,
                )
            vector_step = next(step for step in trace if step["step"] == "vector_search")
            assert vector_step["fallback"] is (recall_name != "hybrid_vector")
            ids = {result["memory"]["id"] for result in results}

        assert ids == expected_ids | {"legacy_null"}


@pytest.mark.parametrize("remedy_branch", ["vector", "keyword_empty", "keyword_filtered"])
def test_hybrid_shiyi_remedy_preserves_federation_boundary(param_env, monkeypatch, remedy_branch):
    """真实补救引擎的早返回也必须经过 SQLite 联邦归属终闸。"""
    from lantai.retrieval import hybrid as hybrid_module
    from lantai.storage.fts import sync_fts

    monkeypatch.setattr(hybrid_module.settings, "VERBATIM_IN_RECALL", False)
    query = "联邦检索隔离实验"
    principal = _agent_principal("agent-a", user_id="user-1", tenant_id="tenant-1")
    session_factory, _ = param_env
    with session_factory() as session:
        for memory_id, federation_id, content, owner in [
            (
                "bound_remedy",
                "fed-b",
                "联邦记忆检索协议",
                "user-1",
            ),
            ("legacy_remedy", None, "联邦记忆检索协议", "user-1"),
            ("foreign_vector", None, "无关向量候选内容", "user-2"),
        ]:
            row = MemoryItem(
                id=memory_id,
                content=content,
                user_id=owner,
                tenant_id="tenant-1",
                federation_id=federation_id,
                shared_scope="swarm_shared",
                lane="rule",
                decay_score=1.0,
            )
            session.add(row)
            session.flush()
            sync_fts(session, row.id, row.content)
        if remedy_branch == "keyword_filtered":
            row = MemoryItem(
                id="visible_verbatim",
                content=query,
                user_id="user-1",
                tenant_id="tenant-1",
                agent_id="agent-a",
                memory_type="verbatim",
                lane="rule",
            )
            session.add(row)
            session.flush()
            sync_fts(session, row.id, row.content)
        session.commit()

        class CandidateVectorStore:
            def search(self, *_args, **_kwargs):
                return [{"id": "foreign_vector", "distance": 0.1}]

        def unavailable_embedding(_queries):
            raise RuntimeError("force keyword fallback")

        with monkeypatch.context() as patch:
            patch.setattr(hybrid_module, "get_vector_store", lambda: CandidateVectorStore())
            if remedy_branch != "vector":
                patch.setattr(hybrid_module, "embed", unavailable_embedding)
            results, trace = hybrid_search(
                query,
                session=session,
                principal=principal,
                use_rerank=False,
                trace=True,
                enable_shiyi=True,
            )
        expected_step = {
            "vector": "shiyi_remedy",
            "keyword_empty": "shiyi_remedy_keyword",
            "keyword_filtered": "shiyi_remedy_keyword_filter",
        }[remedy_branch]
        assert expected_step in {step["step"] for step in trace}
        assert {result["memory"]["id"] for result in results} == {"legacy_remedy"}


@pytest.mark.parametrize("remedy_branch", ["direct", "vector", "keyword_empty", "keyword_filtered"])
@pytest.mark.parametrize(
    "visible_agent, visible_scope, visible_federation",
    [
        ("agent-a", "private", "fed-a"),
        ("agent-b", "swarm_shared", "fed-a"),
        (None, "private", None),
    ],
)
def test_shiyi_agent_private_filter_precedes_result_limit(
    param_env, monkeypatch, remedy_branch, visible_agent, visible_scope, visible_federation
):
    """其他 Agent 的私有候选不得泄露或挤占可见补救结果的名额。"""
    from lantai.cognition.shiyi import ShiyiEngine
    from lantai.retrieval import hybrid as hybrid_module
    from lantai.storage.fts import sync_fts

    monkeypatch.setattr(hybrid_module.settings, "VERBATIM_IN_RECALL", False)
    query = "联邦检索隔离实验"
    principal = _agent_principal(
        "agent-a", user_id="user-1", tenant_id="tenant-1", federation_id="fed-a"
    )
    session_factory, _ = param_env
    with session_factory() as session:
        specs = [
            (f"01-peer-private-{i}", "联邦记忆检索协议", "user-1", "agent-b", "fed-a", "private")
            for i in range(6)
        ]
        specs.extend(
            [
                (
                    "99-visible",
                    "联邦记忆检索协议",
                    "user-1",
                    visible_agent,
                    visible_federation,
                    visible_scope,
                ),
                ("foreign-vector", "无关向量候选内容", "user-2", "agent-a", None, "private"),
            ]
        )
        if remedy_branch == "keyword_filtered":
            specs.append(("00-filtered", query, "user-1", "agent-a", "fed-a", "private"))
        for memory_id, content, owner, agent, federation, scope in specs:
            row = MemoryItem(
                id=memory_id,
                content=content,
                user_id=owner,
                tenant_id="tenant-1",
                agent_id=agent,
                federation_id=federation,
                shared_scope=scope,
                memory_type="verbatim" if memory_id == "00-filtered" else "fact",
                lane="rule",
                decay_score=1.0,
            )
            session.add(row)
            session.flush()
            sync_fts(session, row.id, row.content)
        session.commit()

        if remedy_branch == "direct":
            results = ShiyiEngine(session=session, principal=principal).remedy_search_pipeline(
                query, limit=1
            )
        else:

            class CandidateVectorStore:
                def search(self, *_args, **_kwargs):
                    return [{"id": "foreign-vector", "distance": 0.1}]

            def unavailable_embedding(_queries):
                raise RuntimeError("force keyword fallback")

            with monkeypatch.context() as patch:
                patch.setattr(hybrid_module, "get_vector_store", lambda: CandidateVectorStore())
                if remedy_branch != "vector":
                    patch.setattr(hybrid_module, "embed", unavailable_embedding)
                results, trace = hybrid_search(
                    query,
                    top_k=1,
                    session=session,
                    principal=principal,
                    use_rerank=False,
                    trace=True,
                    enable_shiyi=True,
                )
            expected_step = {
                "vector": "shiyi_remedy",
                "keyword_empty": "shiyi_remedy_keyword",
                "keyword_filtered": "shiyi_remedy_keyword_filter",
            }[remedy_branch]
            assert expected_step in {step["step"] for step in trace}
        assert [result["memory"]["id"] for result in results] == ["99-visible"]


@pytest.mark.parametrize(
    "bound_tenant, bound_owner",
    [(None, "user-1"), ("tenant-1", None), ("tenant-1", "other-user")],
)
def test_shiyi_bound_identity_filter_precedes_result_limit(param_env, bound_tenant, bound_owner):
    """同联邦但归属不全或不同的共享行不能挤掉兼容旧行。"""
    from lantai.cognition.shiyi import ShiyiEngine

    principal = _agent_principal(
        "agent-a", user_id="user-1", tenant_id="tenant-1", federation_id="fed-a"
    )
    session_factory, _ = param_env
    with session_factory() as session:
        session.add_all(
            [
                MemoryItem(
                    id="01-incomplete-bound",
                    content="联邦记忆检索协议",
                    tenant_id=bound_tenant,
                    user_id=bound_owner,
                    agent_id="agent-a",
                    federation_id="fed-a",
                    shared_scope="swarm_shared",
                    lane="rule",
                    confidence=0.99,
                ),
                MemoryItem(
                    id="99-visible-legacy",
                    content="联邦记忆检索协议",
                    tenant_id="tenant-1",
                    user_id="user-1",
                    lane="rule",
                    confidence=0.5,
                ),
            ]
        )
        session.commit()
        results = ShiyiEngine(session=session, principal=principal).remedy_search_pipeline(
            "联邦检索隔离实验", limit=1
        )
    assert [result["memory"]["id"] for result in results] == ["99-visible-legacy"]


@pytest.mark.parametrize("bound_agent, bound_federation", [("", "fed-a"), ("agent-a", "")])
def test_shiyi_empty_binding_filter_precedes_result_limit(param_env, bound_agent, bound_federation):
    """空串归属不是 NULL 历史行，不能占用合法补救结果的名额。"""
    from lantai.cognition.shiyi import ShiyiEngine

    principal = _agent_principal(
        "agent-a", user_id="user-1", tenant_id="tenant-1", federation_id="fed-a"
    )
    session_factory, _ = param_env
    with session_factory() as session:
        session.add_all(
            [
                MemoryItem(
                    id="01-invalid-binding",
                    content="联邦记忆检索协议",
                    tenant_id="tenant-1",
                    user_id="user-1",
                    agent_id=bound_agent,
                    federation_id=bound_federation,
                    lane="rule",
                    confidence=0.99,
                ),
                MemoryItem(
                    id="99-visible-legacy",
                    content="联邦记忆检索协议",
                    tenant_id="tenant-1",
                    user_id="user-1",
                    lane="rule",
                    confidence=0.5,
                ),
            ]
        )
        session.commit()
        results = ShiyiEngine(session=session, principal=principal).remedy_search_pipeline(
            "联邦检索隔离实验", limit=1
        )
    assert [result["memory"]["id"] for result in results] == ["99-visible-legacy"]


def test_shiyi_bound_key_lane_permissions_remain_an_intersection(param_env, monkeypatch):
    """部署白名单不能拓宽已绑定密钥在鉴权入口算好的泳道权限。"""
    from lantai.cognition.shiyi import ShiyiEngine
    from lantai.core.settings import settings

    monkeypatch.setattr(settings, "AGENT_LANE_BINDINGS", {"agent-a": ["general", "secret"]})
    principal = Principal(
        user_id="user-1",
        agent_id="agent-a",
        allowed_lanes=["general"],
        workspace_bound=True,
    )
    session_factory, _ = param_env
    with session_factory() as session:
        for memory_id, lane, confidence in (
            ("01-secret", "secret", 0.99),
            ("99-general", "general", 0.5),
        ):
            session.add(
                MemoryItem(
                    id=memory_id,
                    content="联邦记忆检索协议",
                    user_id="user-1",
                    agent_id="agent-a",
                    lane=lane,
                    confidence=confidence,
                )
            )
        session.commit()
        result = ShiyiEngine(session=session, principal=principal).remedy_search_pipeline(
            "联邦检索隔离实验", limit=1
        )
    assert [row["memory"]["id"] for row in result] == ["99-general"]


def test_add_raw_memory_with_shared_scope(param_env):
    """验证原文直存 add_raw_memory 写入 shared_scope 与 agent_id"""
    session_factory, _ = param_env
    p_agent = _agent_principal("agent-X", user_id="u1", tenant_id="t1")

    from lantai.models.schemas import RawMemoryReq
    from lantai.services.memory_service import add_raw_memory

    req = RawMemoryReq(
        content="全体 Agent 必须在会话结束前萃取会话精华（含英咀华）",
        lane="rule",
        shared_scope="swarm_shared",
    )
    res = add_raw_memory(
        req,
        user_id=p_agent.user_id,
        tenant_id=p_agent.tenant_id,
        agent_id=p_agent.agent_id,
        principal=p_agent,
    )
    assert res.get("memory_id") is not None

    with session_factory() as s:
        item = s.get(MemoryItem, res["memory_id"])
        assert item is not None
        assert item.shared_scope == "swarm_shared"
        assert item.agent_id == "agent-X"


def test_api_and_mcp_shared_scope_integration(param_env):
    """验证 REST API 与 MCP 工具在同袍机制下的兼容与调用"""
    session_factory, _ = param_env

    # 1. 种子入库
    with session_factory() as s:
        m_shared = MemoryItem(
            id="mem_mcp_shared",
            content="同袍公共知识：分布式向量召回超时重试必须遵循指数退避",
            user_id="default",
            agent_id="agent-1",
            shared_scope="swarm_shared",
            lane="rule",
            decay_score=1.0,
        )
        s.add(m_shared)
        s.commit()
        from lantai.storage.fts import sync_fts

        sync_fts(s, m_shared.id, m_shared.content)
        s.commit()

    # 2. REST API /search 传递 shared_scope
    client = TestClient(app)
    resp = client.post(
        "/search",
        json={
            "query": "指数退避 向量召回",
            "shared_scope": "swarm_shared",
            "force": True,
        },
    )
    assert resp.status_code == 200
    res_items = resp.json()["results"]
    assert any(
        i.get("id") == "mem_mcp_shared" or i.get("memory", {}).get("id") == "mem_mcp_shared"
        for i in res_items
    )

    # 3. MCP handle_search 传递 shared_scope
    from lantai.cli.mcp import handle_search

    mcp_res = handle_search(
        {
            "query": "指数退避 向量召回",
            "shared_scope": "swarm_shared",
            "force": True,
        }
    )
    assert any(
        i.get("id") == "mem_mcp_shared" or i.get("memory", {}).get("id") == "mem_mcp_shared"
        for i in mcp_res["results"]
    )


def test_mcp_search_uses_trusted_federation_and_isolates_other_agents(param_env, monkeypatch):
    """真实 MCP 搜索须召回同联邦公共记忆，并挡住私有与异联邦记忆。"""
    from lantai.cli.mcp import TOOLS, handle_search
    from lantai.core.settings import settings
    from lantai.storage.fts import sync_fts

    session_factory, _ = param_env
    with monkeypatch.context() as patch:
        patch.setattr(settings, "AGENT_FEDERATION_BINDINGS", {"t1|u1|agent-b": "fed-a"})
        with session_factory() as session:
            for memory_id, federation_id, shared_scope in (
                ("mcp-fed-shared", "fed-a", "swarm_shared"),
                ("mcp-fed-private", "fed-a", "private"),
                ("mcp-other-shared", "fed-b", "swarm_shared"),
                ("mcp-legacy-shared", None, "swarm_shared"),
            ):
                row = MemoryItem(
                    id=memory_id,
                    content="federation shared protocol knowledge",
                    user_id="u1",
                    tenant_id="t1",
                    agent_id="agent-a",
                    federation_id=federation_id,
                    shared_scope=shared_scope,
                    lane="rule",
                    decay_score=1.0,
                )
                session.add(row)
                session.flush()
                sync_fts(session, row.id, row.content)
            session.commit()

        arguments = {
            "query": "federation shared protocol knowledge",
            "user_id": "u1",
            "tenant_id": "t1",
            "agent_id": "agent-b",
            "force": True,
        }
        for federation_params in ({}, {"federation_id": "fed-a"}):
            result = handle_search({**arguments, **federation_params})
            assert {item["memory"]["id"] for item in result["results"]} == {
                "mcp-fed-shared",
                "mcp-legacy-shared",
            }
        with pytest.raises(ValueError, match="federation mismatch"):
            handle_search({**arguments, "federation_id": "fed-b"})

    properties = TOOLS["search"]["inputSchema"]["properties"]
    assert {"tenant_id", "agent_id", "federation_id"} <= properties.keys()
