"""Legacy HTTP deletes bind the empty impact preview to the write transaction."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine

from lantai.core.auth import Principal, get_current_user
from lantai.models.tables import ConversationJob, ConversationMessage, MemoryItem, RawDocument
from lantai.storage.fts import init_fts, sync_fts


@pytest.fixture
def deletion_api(tmp_path, monkeypatch):
    from lantai.api import routes_conversation, routes_sources, routes_terminal
    from lantai.core.settings import settings
    from lantai.retrieval import hybrid
    from lantai.services.conversation_service import MessageStore
    from lantai.storage import db

    engine = create_engine(
        f"sqlite:///{tmp_path / 'legacy-deletion.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    with engine.connect() as connection:
        init_fts(connection.connection.driver_connection)

    def factory():
        return Session(engine)

    class OfflineVectorStore:
        def delete(self, memory_ids):
            pass

    monkeypatch.setattr(db, "get_session", factory)
    monkeypatch.setattr(routes_terminal, "get_session", factory)
    monkeypatch.setattr(hybrid, "get_vector_store", lambda: OfflineVectorStore())
    monkeypatch.setattr(settings, "FEATURE_CONVERSATION_CAPTURE", True)
    principal = Principal(user_id="owner")
    app = FastAPI()
    app.include_router(routes_terminal.router)
    app.include_router(routes_sources.router)
    app.include_router(routes_conversation.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[routes_conversation.authenticate_conversation_request] = (
        lambda request: principal
    )
    app.dependency_overrides[routes_conversation.get_message_store] = lambda: MessageStore(engine)
    client = TestClient(app, headers={"Authorization": "Bearer synthetic-deletion-test"})
    try:
        yield SimpleNamespace(
            client=client,
            app=app,
            factory=factory,
            engine=engine,
            principal=principal,
        )
    finally:
        client.close()
        engine.dispose()


def _seed_source(env, source_kind, *, user_id="owner"):
    source_id = f"root-{source_kind}"
    with env.factory() as session:
        if source_kind == "memory":
            session.add(MemoryItem(id=source_id, content="original", user_id=user_id))
            sync_fts(session, source_id, "original")
            path = f"/terminal/memory/{source_id}"
        elif source_kind == "document":
            session.add(
                RawDocument(
                    id=source_id,
                    source_type="test",
                    source_id="synthetic",
                    url="",
                    title="synthetic document",
                    content_hash="synthetic-document-hash",
                    content="original",
                    user_id=user_id,
                )
            )
            path = f"/documents/{source_id}"
        else:
            session.add(
                ConversationMessage(
                    id=source_id,
                    host_id="test-host",
                    conversation_id="test-conversation",
                    source_message_id="test-source",
                    role="user",
                    content="original",
                    content_hash="synthetic-message-hash",
                    user_id=user_id,
                )
            )
            session.add(ConversationJob(id="root-job", message_id=source_id, status="pending"))
            path = f"/conversation/messages/{source_id}"
        session.commit()
    return source_id, path


@pytest.mark.parametrize("source_kind", ["memory", "document", "message"])
def test_new_dependency_after_legacy_precheck_aborts_entire_http_delete(
    deletion_api, monkeypatch, source_kind
):
    from lantai.services import deletion_service

    source_id, path = _seed_source(deletion_api, source_kind)
    original = deletion_service.require_preview_for_legacy_delete
    previews = []

    def interleave_dependency(*args, **kwargs):
        preview = original(*args, **kwargs)
        previews.append(preview)
        # Commit on a different real connection after the read-only precheck.
        with deletion_api.factory() as session:
            session.add(
                MemoryItem(
                    id="late-dependent",
                    content="new dependent",
                    source_ids=[source_id],
                    user_id="owner",
                )
            )
            sync_fts(session, "late-dependent", "new dependent")
            session.commit()
        return preview

    monkeypatch.setattr(
        deletion_service, "require_preview_for_legacy_delete", interleave_dependency
    )
    response = deletion_api.client.delete(path)

    assert len(previews) == 1
    assert previews[0]["affected"] == []
    assert previews[0]["artifacts"] == []
    assert response.status_code == 409, response.text
    with deletion_api.factory() as session:
        assert session.get(MemoryItem, "late-dependent").status == "active"
        model = {"memory": MemoryItem, "document": RawDocument, "message": ConversationMessage}[
            source_kind
        ]
        root = session.get(model, source_id)
        assert root is not None
        assert root.content == "original"
        if source_kind == "message":
            assert root.status == "stored"
            assert session.get(ConversationJob, "root-job").status == "pending"
