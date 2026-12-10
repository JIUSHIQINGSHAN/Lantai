import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import lantai.storage.db as db_module
from lantai.api.app import app
from lantai.core.ids import new_id
from lantai.models.tables import DocumentChunk, MemoryCandidate, MemoryEdge, MemoryItem, RawDocument
from lantai.storage.fts import sync_fts


@pytest.fixture
def mem_db(monkeypatch):
    test_engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(test_engine)

    from lantai.storage.fts import init_fts

    init_fts(test_engine.raw_connection())

    # 模块级 engine 仅本测试内生效，测试后由 monkeypatch 还原，防顺序污染
    monkeypatch.setattr(db_module, "engine", test_engine)
    monkeypatch.setattr(
        "lantai.retrieval.hybrid.get_vector_store",
        lambda: type("OfflineVS", (), {"delete": lambda self, ids: None})(),
    )

    def session_factory():
        return Session(test_engine)

    return session_factory, test_engine


@pytest.fixture
def client(mem_db):
    from lantai.core.auth import Principal, get_current_user

    # allowed_lanes=None（未绑定）而非 []：[] 是「绑定了但一条都不给」，
    # ensure_can_delete 的 lane 检查会挡掉所有删除——本文件测的是级联语义，
    # 不是泳道 ACL（泳道维度由 test_tree_ownership 等覆盖）。
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="test", allowed_lanes=None
    )
    yield TestClient(app)
    # 只摘除本 fixture 的 override；clear() 会连带清掉其他测试注册的依赖覆盖
    app.dependency_overrides.pop(get_current_user, None)


def test_document_cascade_delete(mem_db, client):
    session_factory, test_engine = mem_db

    # Setup data
    doc_id = new_id("doc")
    cand_id = new_id("cand")
    mem_id = new_id("mem")

    with session_factory() as s:
        # 1. RawDocument
        doc = RawDocument(
            id=doc_id,
            source_type="web",
            source_id="src1",
            url="",
            title="Test Doc",
            content_hash="hash1",
            content="Content",
            user_id="test",
        )
        s.add(doc)

        # 2. DocumentChunk
        chunk = DocumentChunk(
            id=new_id("chunk"),
            document_id=doc_id,
            chunk_index=0,
            text="Content",
            user_id="test",
        )
        s.add(chunk)

        # 3. MemoryCandidate
        cand = MemoryCandidate(id=cand_id, document_id=doc_id, summary="sum", user_id="test")
        s.add(cand)

        # 4. MemoryItem
        mem = MemoryItem(id=mem_id, content="memory content", user_id="test")
        s.add(mem)
        sync_fts(s, mem_id, mem.content)

        # 5. MemoryEdge (linking doc to mem)
        edge = MemoryEdge(
            id=new_id("edge"),
            source_memory_id=doc_id,
            target_memory_id=mem_id,
            relation="extract",
            user_id="test",
        )
        s.add(edge)

        s.commit()

    # Verify data exists
    with session_factory() as s:
        assert s.get(RawDocument, doc_id) is not None
        assert s.get(MemoryItem, mem_id) is not None
        assert len(s.exec(select(MemoryEdge)).all()) == 1

    # The legacy endpoint must request review before removing associated rows.
    resp = client.delete(f"/documents/{doc_id}")
    assert resp.status_code == 409, resp.text
    preview = client.post(
        "/deletions/preview", json={"source_kind": "document", "source_id": doc_id}
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["affected"] == [
        {
            "id": mem_id,
            "content": "memory content",
            "status": "active",
            "disposition": "unsupported",
            "independent_source_ids": [],
        }
    ]
    resp = client.post(
        "/deletions/apply",
        json={
            "source_kind": "document",
            "source_id": doc_id,
            "action": "delete",
            "preview_token": preview.json()["preview_token"],
            "confirm": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert resp.json()["deleted"] == [mem_id]

    # Verify deletion
    with session_factory() as s:
        assert s.get(RawDocument, doc_id) is None
        assert len(s.exec(select(DocumentChunk)).all()) == 0
        assert len(s.exec(select(MemoryCandidate)).all()) == 0
        assert len(s.exec(select(MemoryEdge)).all()) == 0
        assert s.get(MemoryItem, mem_id) is None
        assert (
            s.connection()
            .exec_driver_sql("SELECT count(*) FROM memory_fts WHERE memory_id = ?", (mem_id,))
            .scalar_one()
            == 0
        )


@pytest.mark.parametrize("independent", [True, False])
def test_document_cascade_delete_partial_memory(mem_db, client, independent):
    """Keep proved independent support active; retain uncertain support for review."""
    session_factory, _ = mem_db

    doc1_id = "doc_1"
    doc2_id = "doc_2"
    mem_id = "mem_shared"

    with session_factory() as s:
        s.add(
            RawDocument(
                id=doc1_id,
                source_type="test",
                source_id="s1",
                url="",
                title="d1",
                content_hash="h1",
                user_id="test",
            )
        )
        s.add(
            RawDocument(
                id=doc2_id,
                source_type="test",
                source_id="s2",
                url="",
                title="d2",
                content_hash="h2",
                content="shared content" if independent else "another claim",
                user_id="test",
            )
        )
        s.add(MemoryItem(id=mem_id, content="shared content", user_id="test"))
        sync_fts(s, mem_id, "shared content")
        s.add(
            MemoryEdge(
                id="e1",
                source_memory_id=doc1_id,
                target_memory_id=mem_id,
                relation="extract",
                user_id="test",
            )
        )
        s.add(
            MemoryEdge(
                id="e2",
                source_memory_id=doc2_id,
                target_memory_id=mem_id,
                relation="extract",
                user_id="test",
            )
        )
        s.commit()

    # Delete doc 1
    resp = client.delete(f"/documents/{doc1_id}")
    assert resp.status_code == 409, resp.text
    preview = client.post(
        "/deletions/preview", json={"source_kind": "document", "source_id": doc1_id}
    )
    assert preview.status_code == 200, preview.text
    disposition = "independently_supported" if independent else "review_required"
    assert [row["disposition"] for row in preview.json()["affected"]] == [disposition]
    resp = client.post(
        "/deletions/apply",
        json={
            "source_kind": "document",
            "source_id": doc1_id,
            "action": "delete",
            "preview_token": preview.json()["preview_token"],
            "confirm": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] == []
    assert resp.json()["preserved"] == ([mem_id] if independent else [])
    assert resp.json()["review_required"] == ([] if independent else [mem_id])

    with session_factory() as s:
        assert s.get(RawDocument, doc1_id) is None
        assert s.get(RawDocument, doc2_id) is not None
        memory = s.get(MemoryItem, mem_id)
        assert memory is not None and memory.content == "shared content"
        assert memory.status == ("active" if independent else "retracted")
        assert s.connection().exec_driver_sql(
            "SELECT count(*) FROM memory_fts WHERE memory_id = ?", (mem_id,)
        ).scalar_one() == (1 if independent else 0)
        edges = s.exec(select(MemoryEdge)).all()
        assert len(edges) == 1
        assert edges[0].source_memory_id == doc2_id
