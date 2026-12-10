"""Public deletion workflow with real SQL; one test also uses physical Chroma."""

import pytest
from fastapi import HTTPException

from lantai.core.acl import Principal
from lantai.models.tables import MemoryItem
from lantai.storage.fts import sync_fts


def _seed(session_factory, *items):
    with session_factory() as session:
        for item in items:
            session.add(item)
            sync_fts(session, item.id, item.content)
        session.commit()


def _memory(ident, content, sources=(), **kwargs):
    return MemoryItem(
        id=ident, content=content, source_ids=list(sources), user_id="owner", **kwargs
    )


def test_foreign_document_children_block_source_deletion(param_env):
    from lantai.models.tables import DocumentChunk, RawDocument
    from lantai.services.deletion_service import preview_deletion

    factory, _ = param_env
    with factory() as session:
        session.add(
            RawDocument(
                id="shared-doc",
                user_id="owner",
                source_type="test",
                source_id="synthetic",
                url="",
                title="合成文档",
                content_hash="shared-doc-hash",
                content="synthetic",
            )
        )
        session.add(
            DocumentChunk(
                id="foreign-chunk",
                document_id="shared-doc",
                user_id="stranger",
                chunk_index=0,
                text="不属于文档所有者的合成内容",
            )
        )
        session.commit()
    with pytest.raises(HTTPException) as denied:
        preview_deletion("document", "shared-doc", principal=Principal(user_id="owner"))
    assert denied.value.status_code == 403
    with factory() as session:
        assert session.get(RawDocument, "shared-doc") is not None
        assert session.get(DocumentChunk, "foreign-chunk") is not None


def test_preview_is_readonly_and_confirmed_delete_retracts_transitive_derivatives(param_env):
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    session_factory, _ = param_env
    _seed(
        session_factory,
        _memory("raw", "青禾会议在三点"),
        _memory("derived", "两点四十五分出发", ["raw"]),
        _memory("second", "先订两点半的车", ["derived"]),
        _memory("unrelated", "办公区有饮水机"),
    )
    principal = Principal(user_id="owner")
    before = preview_deletion("memory", "raw", principal=principal)
    assert {row["id"] for row in before["affected"]} == {"derived", "second"}
    assert all(row["disposition"] == "unsupported" for row in before["affected"])
    with session_factory() as session:
        assert session.get(MemoryItem, "raw") is not None
        assert session.get(MemoryItem, "second").status == "active"
    with pytest.raises(ValueError, match="confirmation"):
        apply_deletion(
            "memory",
            "raw",
            action="retract",
            preview_token=before["preview_token"],
            principal=principal,
        )
    result = apply_deletion(
        "memory",
        "raw",
        action="retract",
        confirm=True,
        preview_token=before["preview_token"],
        principal=principal,
    )
    assert result["ok"] and result["retracted"] == ["derived", "second"]
    with session_factory() as session:
        assert session.get(MemoryItem, "raw") is None
        assert session.get(MemoryItem, "derived").status == "retracted"
        assert session.get(MemoryItem, "second").status == "retracted"
        assert session.get(MemoryItem, "unrelated").status == "active"


def test_independent_support_is_kept_but_unproven_mixed_support_is_only_suspended(param_env):
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    session_factory, _ = param_env
    _seed(
        session_factory,
        _memory("raw", "青禾会议在三点"),
        _memory("independent", "青禾会议在三点"),
        _memory("supported", "青禾会议在三点", ["raw", "independent"]),
        _memory("mixed", "两点四十五分出发", ["raw", "independent"]),
        _memory("only", "只由原话推断", ["raw"]),
    )
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "raw", principal=principal)
    states = {row["id"]: row["disposition"] for row in preview["affected"]}
    assert states == {
        "supported": "independently_supported",
        "mixed": "review_required",
        "only": "unsupported",
    }
    out = apply_deletion(
        "memory",
        "raw",
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    assert out["deleted"] == ["only", "raw"]
    assert out["preserved"] == ["supported"]
    with session_factory() as session:
        assert session.get(MemoryItem, "supported").status == "active"
        assert session.get(MemoryItem, "independent").status == "active"
        assert session.get(MemoryItem, "mixed").status == "retracted"


def test_stale_preview_and_foreign_identity_never_write(param_env):
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    session_factory, _ = param_env
    _seed(session_factory, _memory("raw", "原话"), _memory("derived", "旧结论", ["raw"]))
    principal = Principal(user_id="owner")
    with pytest.raises(HTTPException) as denied:
        preview_deletion("memory", "raw", principal=Principal(user_id="stranger"))
    assert denied.value.status_code == 403
    preview = preview_deletion("memory", "raw", principal=principal)
    with session_factory() as session:
        item = session.get(MemoryItem, "derived")
        item.content = "已由用户独立更正"
        session.add(item)
        session.commit()
    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "memory",
            "raw",
            action="delete",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    with session_factory() as session:
        assert session.get(MemoryItem, "raw") is not None
        assert session.get(MemoryItem, "derived").content == "已由用户独立更正"


def test_document_source_is_in_preview_fingerprint(param_env):
    from lantai.models.tables import DocumentChunk, RawDocument
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    factory, _ = param_env
    with factory() as session:
        session.add(
            RawDocument(
                id="token-doc",
                user_id="owner",
                source_type="test",
                source_id="synthetic",
                url="",
                title="合成文档",
                content_hash="token-doc-hash",
                content="synthetic",
            )
        )
        session.add(
            DocumentChunk(
                id="token-chunk",
                document_id="token-doc",
                user_id="owner",
                chunk_index=0,
                text="初始附件",
            )
        )
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("document", "token-doc", principal=principal)
    with factory() as session:
        chunk = session.get(DocumentChunk, "token-chunk")
        chunk.text = "确认前被替换的附件"
        session.add(chunk)
        session.commit()
    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "document",
            "token-doc",
            action="delete",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    with factory() as session:
        assert session.get(RawDocument, "token-doc") is not None
        assert session.get(DocumentChunk, "token-chunk").text == "确认前被替换的附件"


def test_document_candidates_chunks_and_transitive_memories_are_disposed(param_env):
    from lantai.models.tables import DocumentChunk, MemoryCandidate, RawDocument
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    factory, _ = param_env
    with factory() as session:
        session.add(
            RawDocument(
                id="doc",
                user_id="owner",
                source_type="test",
                source_id="fixture",
                url="",
                title="合成文档",
                content_hash="synthetic-doc",
                content="青禾三点开会",
            )
        )
        session.add(
            DocumentChunk(
                id="chunk", user_id="owner", document_id="doc", chunk_index=0, text="青禾三点开会"
            )
        )
        session.add(MemoryCandidate(id="candidate", user_id="owner", document_id="doc"))
        session.commit()
    _seed(
        factory,
        _memory("derived", "从文档提炼", ["candidate"]),
        _memory("chunk-derived", "从片段提炼", ["chunk"]),
        _memory("second", "二次提炼", ["derived"]),
    )
    principal = Principal(user_id="owner")
    preview = preview_deletion("document", "doc", principal=principal)
    assert {item["id"] for item in preview["affected"]} == {"derived", "second", "chunk-derived"}
    result = apply_deletion(
        "document",
        "doc",
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    assert result["deleted"] == ["chunk-derived", "derived", "second"]
    with factory() as session:
        assert session.get(RawDocument, "doc") is None
        assert session.get(DocumentChunk, "chunk") is None
        assert session.get(MemoryCandidate, "candidate") is None


def test_message_tombstone_cancels_work_and_suspends_derived_memory(param_env):
    from lantai.models.tables import ConversationJob, ConversationMessage
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    factory, _ = param_env
    with factory() as session:
        session.add(
            ConversationMessage(
                id="message",
                user_id="owner",
                host_id="test",
                conversation_id="one",
                source_message_id="one",
                role="user",
                content="青禾会议三点",
                content_hash="hash",
            )
        )
        session.add(
            ConversationJob(
                id="job",
                message_id="message",
                status="processing",
                token="synthetic-lease",
                lease_until=100.0,
            )
        )
        session.commit()
    _seed(
        factory, _memory("derived", "会前订车", provenance={"conversation_message_id": "message"})
    )
    principal = Principal(user_id="owner")
    preview = preview_deletion("message", "message", principal=principal)
    result = apply_deletion(
        "message",
        "message",
        action="retract",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    assert result["retracted"] == ["derived"]
    with factory() as session:
        message, job = (
            session.get(ConversationMessage, "message"),
            session.get(ConversationJob, "job"),
        )
        assert (
            message.status == "deleted" and message.content == "" and message.content_hash is None
        )
        assert job.status == "cancelled" and job.token is None and job.lease_until is None


def test_cycles_do_not_count_as_independent_evidence(param_env):
    from lantai.models.tables import MemoryEdge
    from lantai.services.deletion_service import preview_deletion

    factory, _ = param_env
    _seed(
        factory,
        _memory("raw", "原文"),
        _memory("a", "推导甲", ["raw", "b"]),
        _memory("b", "推导乙", ["a"]),
        _memory("c", "边关系推导"),
    )
    with factory() as session:
        session.add(
            MemoryEdge(id="edge", source_memory_id="b", target_memory_id="c", relation="supports")
        )
        session.commit()
    preview = preview_deletion("memory", "raw", principal=Principal(user_id="owner"))
    assert {row["id"]: row["disposition"] for row in preview["affected"]} == {
        "a": "unsupported",
        "b": "unsupported",
        "c": "unsupported",
    }


def test_disposal_updates_real_vectors_fts_and_facts_but_preserves_independent(
    param_env, tmp_path, monkeypatch
):
    from sqlmodel import select

    from lantai.core.settings import settings
    from lantai.models.tables import FactAtomic, FactEntity, MemoryAuditEvent
    from lantai.retrieval import hybrid
    from lantai.services.deletion_service import apply_deletion, preview_deletion
    from lantai.storage.vector_store import ChromaVectorStore

    factory, _ = param_env
    monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "vectors"))
    monkeypatch.setattr(settings, "EMBED_MODEL", "synthetic-disposal")
    store = ChromaVectorStore()
    items = [
        _memory("raw", "青禾会议三点"),
        _memory("derived", "提前订车", ["raw"]),
        _memory("other", "青禾会议三点"),
        _memory("safe", "青禾会议三点", ["raw", "other"]),
    ]
    _seed(factory, *items)
    for ident in ("raw", "derived", "other", "safe"):
        store.add([ident], [[1.0, 0.0]], [{"lane": "fact"}])
    with factory() as session:
        for ident in ("derived", "safe"):
            session.add(
                FactAtomic(
                    id="fact-" + ident,
                    source_memory_id=ident,
                    statement="合成事实",
                    predicate="test",
                )
            )
            session.add(FactEntity(fact_id="fact-" + ident, entity_name="青禾", role="subject"))
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "raw", principal=principal)
    with monkeypatch.context() as patcher:
        patcher.setattr(hybrid, "get_vector_store", lambda: store)
        result = apply_deletion(
            "memory",
            "raw",
            action="retract",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    assert not result["warnings"] and not result["vector_cleanup_pending"]
    assert not store.has("raw") and not store.has("derived")
    assert store.has("other") and store.has("safe")
    with factory() as session:
        ids = {
            row[0]
            for row in session.connection().exec_driver_sql("SELECT memory_id FROM memory_fts")
        }
        assert ids == {"other", "safe"}
        assert session.get(FactAtomic, "fact-derived") is None
        assert session.get(FactEntity, ("fact-derived", "青禾", "subject")) is None
        assert session.get(FactAtomic, "fact-safe") is not None
        events = session.exec(select(MemoryAuditEvent)).all()
        assert {e.memory_id for e in events} == {"raw", "derived"}
        assert all(not hasattr(e, "content") for e in events)


def test_deletion_audit_never_retains_source_or_derivative_text(param_env):
    from sqlmodel import select

    from lantai.models.tables import MemoryAuditEvent
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    factory, _ = param_env
    secret_root = "synthetic private root phrase"
    secret_derived = "synthetic derivative phrase"
    _seed(
        factory,
        _memory("audit-root", secret_root),
        _memory("audit-derived", secret_derived, ["audit-root"]),
    )
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "audit-root", principal=principal)
    apply_deletion(
        "memory",
        "audit-root",
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    with factory() as session:
        rows = session.exec(select(MemoryAuditEvent)).all()
        assert {row.memory_id for row in rows} == {"audit-root", "audit-derived"}
        assert all(not hasattr(row, "content") for row in rows)
        assert all(
            secret not in row.model_dump_json()
            for row in rows
            for secret in (secret_root, secret_derived)
        )


def test_sql_failure_rolls_back_whole_disposal(param_env):
    from sqlalchemy.exc import IntegrityError

    from lantai.services.deletion_service import apply_deletion, preview_deletion

    factory, engine = param_env
    _seed(factory, _memory("raw", "原文"), _memory("derived", "推导", ["raw"]))
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER reject_disposal BEFORE UPDATE ON memoryitem "
            "BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END"
        )
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "raw", principal=principal)
    with pytest.raises(IntegrityError, match="synthetic rollback"):
        apply_deletion(
            "memory",
            "raw",
            action="retract",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    with factory() as session:
        assert session.get(MemoryItem, "raw") is not None
        assert session.get(MemoryItem, "derived").status == "active"
        assert session.connection().exec_driver_sql("SELECT count(*) FROM memory_fts").scalar() == 2


def test_http_requires_preview_confirmation_and_authenticated_scope(param_env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lantai.api.routes_memory import router
    from lantai.core.auth import get_current_user

    factory, _ = param_env
    _seed(factory, _memory("raw", "原文"), _memory("derived", "推导", ["raw"]))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: Principal(user_id="owner")
    client = TestClient(app)
    body = {"source_kind": "memory", "source_id": "raw"}
    preview = client.post("/deletions/preview", json=body)
    assert preview.status_code == 200
    body.update(preview_token=preview.json()["preview_token"], action="delete")
    assert client.post("/deletions/apply", json=body).status_code == 409
    body["confirm"] = True
    assert client.post("/deletions/apply", json=body).json()["deleted"] == ["derived", "raw"]


@pytest.mark.parametrize("source_kind", ["memory", "document", "message"])
def test_legacy_delete_routes_require_preview_for_affected_sources(
    param_env, monkeypatch, source_kind
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lantai.api import routes_conversation, routes_sources, routes_terminal
    from lantai.api.routes_memory import router as memory_router
    from lantai.core.auth import get_current_user
    from lantai.core.settings import settings
    from lantai.models.tables import ConversationJob, ConversationMessage, RawDocument
    from lantai.services.conversation_service import MessageStore

    factory, engine = param_env
    principal = Principal(user_id="owner")
    if source_kind == "memory":
        _seed(
            factory,
            _memory("legacy-source", "原话"),
            _memory("legacy-derived", "衍生结论", ["legacy-source"]),
        )
        path = "/terminal/memory/legacy-source"
    elif source_kind == "document":
        with factory() as session:
            session.add(
                RawDocument(
                    id="legacy-doc",
                    user_id="owner",
                    source_type="test",
                    source_id="fixture",
                    url="",
                    title="合成文档",
                    content_hash="legacy-doc-hash",
                    content="原文",
                )
            )
            session.add(
                MemoryItem(
                    id="legacy-derived",
                    content="衍生结论",
                    source_ids=["legacy-doc"],
                    user_id="owner",
                )
            )
            session.commit()
        path = "/documents/legacy-doc"
    else:
        with factory() as session:
            session.add(
                ConversationMessage(
                    id="legacy-message",
                    user_id="owner",
                    host_id="test",
                    conversation_id="one",
                    source_message_id="one",
                    role="user",
                    content="原话",
                    content_hash="message-hash",
                )
            )
            session.add(
                ConversationJob(id="legacy-job", message_id="legacy-message", status="pending")
            )
            session.add(
                MemoryItem(
                    id="legacy-derived",
                    content="衍生结论",
                    user_id="owner",
                    provenance={"conversation_message_id": "legacy-message"},
                )
            )
            session.commit()
        path = "/conversation/messages/legacy-message"

    monkeypatch.setattr(routes_terminal, "get_session", factory)
    monkeypatch.setattr(settings, "FEATURE_CONVERSATION_CAPTURE", True)
    app = FastAPI()
    app.include_router(memory_router)
    app.include_router(routes_terminal.router)
    app.include_router(routes_sources.router)
    app.include_router(routes_conversation.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[routes_conversation.authenticate_conversation_request] = (
        lambda request: principal
    )
    app.dependency_overrides[routes_conversation.get_message_store] = lambda: MessageStore(engine)

    with TestClient(app, headers={"Authorization": "Bearer synthetic-test-identity"}) as client:
        response = client.delete(path)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["preview_endpoint"] == "/deletions/preview"
    with factory() as session:
        assert session.get(MemoryItem, "legacy-derived").status == "active"
        if source_kind == "memory":
            assert session.get(MemoryItem, "legacy-source") is not None
        elif source_kind == "document":
            assert session.get(RawDocument, "legacy-doc") is not None
        else:
            assert session.get(ConversationMessage, "legacy-message").status == "stored"


def test_unrelated_changes_do_not_invalidate_a_confirmed_impact_scope(param_env):
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    factory, _ = param_env
    _seed(
        factory,
        _memory("raw", "原文"),
        _memory("derived", "推导", ["raw"]),
        _memory("unrelated", "别的事情"),
    )
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "raw", principal=principal)
    with factory() as session:
        item = session.get(MemoryItem, "unrelated")
        item.content = "无关内容已经更正"
        session.add(item)
        session.commit()
    result = apply_deletion(
        "memory",
        "raw",
        action="retract",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    assert result["retracted"] == ["derived"]


def test_unattributed_legacy_source_requires_explicit_admin(param_env):
    from lantai.services.deletion_service import preview_deletion

    factory, _ = param_env
    _seed(factory, MemoryItem(id="legacy", content="未登记属主的原文"))
    with pytest.raises(HTTPException) as refused:
        preview_deletion("memory", "legacy", principal=Principal(user_id="owner"))
    assert refused.value.status_code == 403
    assert (
        preview_deletion("memory", "legacy", principal=Principal(role="admin"))["source_id"]
        == "legacy"
    )


@pytest.mark.parametrize("source_kind", ["memory", "document"])
def test_legacy_http_delete_does_not_bypass_unattributed_source_review(
    param_env, monkeypatch, source_kind
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lantai.api import routes_sources, routes_terminal
    from lantai.api.routes_memory import router as memory_router
    from lantai.core.auth import get_current_user
    from lantai.core.settings import settings
    from lantai.models.tables import RawDocument

    factory, _ = param_env
    if source_kind == "memory":
        _seed(factory, MemoryItem(id="unowned-source", content="无属主的原话"))
        path = "/terminal/memory/unowned-source"
    else:
        with factory() as session:
            session.add(
                RawDocument(
                    id="unowned-document",
                    source_type="test",
                    source_id="fixture",
                    url="",
                    title="无属主文档",
                    content_hash="unowned-document-hash",
                    content="原话",
                )
            )
            session.commit()
        path = "/documents/unowned-document"

    monkeypatch.setattr(routes_terminal, "get_session", factory)
    app = FastAPI()
    app.include_router(memory_router)
    app.include_router(routes_terminal.router)
    app.include_router(routes_sources.router)
    app.dependency_overrides[get_current_user] = lambda: Principal(user_id="owner")

    with TestClient(app) as client:
        response = client.delete(path)

    assert response.status_code == 403, response.text
    with factory() as session:
        if source_kind == "memory":
            assert session.get(MemoryItem, "unowned-source") is not None
        else:
            assert session.get(RawDocument, "unowned-document") is not None


def test_vector_cleanup_failure_is_reported_and_does_not_resurrect_recall(
    param_env, tmp_path, monkeypatch
):
    from lantai.core.settings import settings
    from lantai.retrieval import hybrid
    from lantai.services.deletion_service import apply_deletion, preview_deletion
    from lantai.storage.vector_store import ChromaVectorStore

    factory, _ = param_env
    _seed(factory, _memory("raw", "青禾原话"), _memory("derived", "青禾推导", ["raw"]))
    monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "vectors"))
    monkeypatch.setattr(settings, "EMBED_MODEL", "synthetic-cleanup-failure")
    monkeypatch.setattr(settings, "RERANKER_ENABLED", False)
    store = ChromaVectorStore()
    store.add(["raw", "derived"], [[1.0, 0.0]] * 2, [{"lane": "general", "user_id": "owner"}] * 2)
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "raw", principal=principal)

    def failed_delete(*args, **kwargs):
        raise OSError("synthetic physical storage failure")

    with monkeypatch.context() as patcher:
        patcher.setattr(hybrid, "get_vector_store", lambda: store)
        patcher.setattr(hybrid, "embed", lambda texts: [[1.0, 0.0] for _ in texts])
        patcher.setattr(type(store), "delete", failed_delete)
        result = apply_deletion(
            "memory",
            "raw",
            action="retract",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
        assert result["vector_cleanup_pending"] == ["derived", "raw"]
        assert result["warnings"]
        assert store.has("raw") and store.has("derived")
        assert hybrid.hybrid_search("青禾", use_rerank=False, principal=principal) == []
