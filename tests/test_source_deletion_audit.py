"""Source-root audit receipts and atomic rollback through real SQLite."""

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from lantai.core.acl import Principal
from lantai.models.tables import (
    ConversationJob,
    ConversationMessage,
    MemoryAuditEvent,
    MemoryItem,
    RawDocument,
)
from lantai.services.deletion_service import apply_deletion, preview_deletion
from lantai.storage.fts import sync_fts

_SOURCE_TEXT = "synthetic private source text"


def _source(kind):
    if kind == "document":
        return RawDocument(
            id="audit-source",
            user_id="owner",
            source_type="test",
            source_id="synthetic",
            url="",
            title="Synthetic document",
            content=_SOURCE_TEXT,
            content_hash="synthetic-stored-hash",
        )
    return ConversationMessage(
        id="audit-source",
        user_id="owner",
        host_id="test",
        conversation_id="synthetic",
        source_message_id="one",
        role="user",
        content=_SOURCE_TEXT,
        content_hash="synthetic-stored-hash",
    )


@pytest.mark.parametrize("source_kind", ["document", "message"])
@pytest.mark.parametrize("action", ["delete", "retract"])
def test_source_without_derivatives_retains_only_audit_metadata(param_env, source_kind, action):
    factory, engine = param_env
    source = _source(source_kind)
    with factory() as session:
        session.add(source)
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion(source_kind, "audit-source", principal=principal, engine=engine)
    assert preview["affected"] == [] and preview["artifacts"] == []

    result = apply_deletion(
        source_kind,
        "audit-source",
        action=action,
        preview_token=preview["preview_token"],
        principal=principal,
        confirm=True,
        engine=engine,
    )

    assert result["ok"]
    with factory() as session:
        events = session.exec(select(MemoryAuditEvent)).all()
        assert len(events) == 1
        audit = events[0]
        assert (audit.memory_id, audit.action, audit.actor, audit.reason) == (
            "audit-source",
            "delete",
            "owner",
            f"confirmed_source_deletion:{source_kind}",
        )
        assert audit.content_hash == (
            "c69038e33923fdc89ed8978032d6afbcf4514220cc03bfdc95c9351ec7b79a6c"
        )
        assert audit.content_len == 29
        assert "content" not in audit.model_dump()
        assert _SOURCE_TEXT not in audit.model_dump_json()
        if source_kind == "document":
            assert session.get(RawDocument, "audit-source") is None
        else:
            message = session.get(ConversationMessage, "audit-source")
            assert (message.status, message.content, message.content_hash) == ("deleted", "", None)


@pytest.mark.parametrize("source_kind", ["document", "message"])
def test_source_audit_insert_failure_rolls_back_deletion_and_related_work(param_env, source_kind):
    factory, engine = param_env
    with factory() as session:
        session.add(_source(source_kind))
        session.add(
            MemoryItem(
                id="audit-derived",
                user_id="owner",
                content="synthetic derivative text",
                source_ids=["audit-source"],
            )
        )
        sync_fts(session, "audit-derived", "synthetic derivative text")
        if source_kind == "message":
            session.add(
                ConversationJob(
                    id="audit-job",
                    message_id="audit-source",
                    status="processing",
                    token="synthetic-lease",
                    lease_until=100.0,
                    reason_code="synthetic-reason",
                )
            )
        session.commit()
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_source_audit BEFORE INSERT ON memory_audit_events "
            "WHEN NEW.memory_id = 'audit-source' "
            "BEGIN SELECT RAISE(ABORT, 'synthetic source audit failure'); END"
        )
    principal = Principal(user_id="owner")
    preview = preview_deletion(source_kind, "audit-source", principal=principal, engine=engine)

    with pytest.raises(IntegrityError, match="synthetic source audit failure"):
        apply_deletion(
            source_kind,
            "audit-source",
            action="delete",
            preview_token=preview["preview_token"],
            principal=principal,
            confirm=True,
            engine=engine,
        )

    with factory() as session:
        source = session.get(
            RawDocument if source_kind == "document" else ConversationMessage,
            "audit-source",
        )
        assert (source.content, source.content_hash) == (_SOURCE_TEXT, "synthetic-stored-hash")
        derived = session.get(MemoryItem, "audit-derived")
        assert (derived.status, derived.content) == ("active", "synthetic derivative text")
        fts_rows = (
            session.connection().exec_driver_sql("SELECT memory_id, content FROM memory_fts").all()
        )
        assert fts_rows == [("audit-derived", "synthetic derivative text")]
        assert session.exec(select(MemoryAuditEvent)).all() == []
        if source_kind == "message":
            assert source.status == "stored"
            job = session.get(ConversationJob, "audit-job")
            assert (job.status, job.token, job.lease_until, job.reason_code) == (
                "processing",
                "synthetic-lease",
                100.0,
                "synthetic-reason",
            )
