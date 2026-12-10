"""Deletion resolves owned candidate/chunk sources consistently across links."""

import pytest
from sqlmodel import select

from lantai.core.auth import Principal
from lantai.eval.delete_residue import scan_residue
from lantai.models.tables import (
    DocumentChunk,
    MemoryCandidate,
    MemoryEdge,
    MemoryItem,
    MemoryProposal,
    RawDocument,
)
from lantai.services.deletion_service import apply_deletion, preview_deletion

_PRINCIPAL = Principal(
    user_id="synthetic-support-owner", tenant_id="synthetic-tenant", agent_id="synthetic-agent"
)
_TEXT = "\u8bb0\u4f4f\uff1a\u5408\u6210\u6863\u6848\u7684\u6821\u9a8c\u6807\u8bb0\u662f SYNTHETIC-SUPPORT-RESIDUE-37B92E\u3002"
_MARKER = "SYNTHETIC-SUPPORT-RESIDUE-37B92E"


@pytest.mark.parametrize("source_kind", ["document", "message"])
def test_actual_extraction_and_application_delete_sole_source_completely(
    param_env, monkeypatch, source_kind
):
    from lantai.core.settings import settings
    from lantai.evolution.promoter import apply_proposal
    from lantai.ingestion.dialogue import ingest_dialogue
    from lantai.services.conversation_consumer import process_next_conversation_job
    from lantai.services.conversation_service import MessageStore

    factory, engine = param_env
    with monkeypatch.context() as patcher:
        patcher.setattr(settings, "DIALOGUE_ENABLED", True)
        patcher.setattr(
            "lantai.evolution.promoter.embed", lambda texts: [[1.0, 0.0] for _ in texts]
        )
        if source_kind == "document":
            ingestion = ingest_dialogue(
                _TEXT,
                user_id=_PRINCIPAL.user_id,
                tenant_id=_PRINCIPAL.tenant_id,
                agent_id=_PRINCIPAL.agent_id,
                session_id="synthetic-support-session",
            )
            candidate_id = ingestion["candidate_id"]
        else:
            capture = MessageStore(engine).capture(
                _PRINCIPAL,
                {
                    "host_id": "synthetic-host",
                    "conversation_id": "synthetic-support-session",
                    "source_message_id": "synthetic-message",
                    "role": "user",
                    "content": _TEXT,
                },
            )
            ingestion = process_next_conversation_job(engine=engine)
            assert ingestion["status"] == "completed"
            candidate_id = ingestion["candidate_id"]
        with factory() as session:
            candidate = session.get(MemoryCandidate, candidate_id)
            document_id = candidate.document_id
            session.add(
                MemoryProposal(
                    id="synthetic-applied-proposal",
                    user_id=candidate.user_id,
                    tenant_id=candidate.tenant_id,
                    agent_id=candidate.agent_id,
                    session_id=candidate.session_id,
                    candidate_id=candidate.id,
                    proposal_type="add",
                    evidence_ids=[candidate.id],
                    status="approved",
                    confidence=0.95,
                    proposed_patch={"content": candidate.summary},
                    provenance=dict(candidate.provenance),
                )
            )
            session.commit()
        applied = apply_proposal("synthetic-applied-proposal", principal=_PRINCIPAL)
        assert applied["ok"]

    memory_id = applied["memory_id"]
    with factory() as session:
        assert session.get(MemoryItem, memory_id).source_ids == [candidate_id]
        edge = session.exec(
            select(MemoryEdge).where(MemoryEdge.target_memory_id == memory_id)
        ).one()
        assert (edge.source_memory_id, edge.relation) == (candidate_id, "supports")
    source_id = document_id if source_kind == "document" else capture["message_id"]
    preview = preview_deletion(source_kind, source_id, principal=_PRINCIPAL, engine=engine)

    assert {row["id"]: row["disposition"] for row in preview["affected"]} == {
        memory_id: "unsupported"
    }
    result = apply_deletion(
        source_kind,
        source_id,
        action="delete",
        preview_token=preview["preview_token"],
        principal=_PRINCIPAL,
        confirm=True,
        engine=engine,
    )

    assert result["deleted"] == [memory_id]
    assert result["retracted"] == []
    assert scan_residue(engine, [_MARKER]) == []


def _seed_edge_only_support(factory, source_kind, owner):
    scope = {
        "user_id": _PRINCIPAL.user_id,
        "tenant_id": _PRINCIPAL.tenant_id,
        "agent_id": _PRINCIPAL.agent_id,
    }
    claim = "synthetic independently witnessed claim"
    with factory() as session:
        session.add(MemoryItem(id="synthetic-root", content="synthetic root", **scope))
        session.add(
            MemoryItem(
                id="synthetic-derived",
                content=claim,
                source_ids=["synthetic-root"],
                **scope,
            )
        )
        session.add(
            RawDocument(
                id="synthetic-independent",
                source_type="synthetic",
                source_id="synthetic-independent",
                url="",
                title="Synthetic independent document",
                content=claim,
                content_hash="synthetic-independent-hash",
                **scope,
            )
        )
        if owner != "missing":
            support_scope = dict(scope)
            if owner == "unknown":
                support_scope["user_id"] = None
            elif owner == "foreign":
                support_scope["user_id"] = "synthetic-stranger"
            if source_kind == "candidate":
                support = MemoryCandidate(
                    id="synthetic-support",
                    document_id="synthetic-independent",
                    summary=claim,
                    **support_scope,
                )
            else:
                support = DocumentChunk(
                    id="synthetic-support",
                    document_id="synthetic-independent",
                    chunk_index=0,
                    text=claim,
                    **support_scope,
                )
            session.add(support)
        session.add(
            MemoryEdge(
                id="synthetic-edge",
                source_memory_id="synthetic-support",
                target_memory_id="synthetic-derived",
                relation="supports",
                **scope,
            )
        )
        session.commit()


@pytest.mark.parametrize("source_kind", ["candidate", "chunk"])
@pytest.mark.parametrize("owner", ["same", "unknown", "foreign", "missing"])
def test_edge_only_support_normalizes_only_known_owned_rows(param_env, source_kind, owner):
    factory, engine = param_env
    _seed_edge_only_support(factory, source_kind, owner)

    preview = preview_deletion("memory", "synthetic-root", principal=_PRINCIPAL, engine=engine)

    expected = "independently_supported" if owner == "same" else "review_required"
    assert {row["id"]: row["disposition"] for row in preview["affected"]} == {
        "synthetic-derived": expected
    }
    result = apply_deletion(
        "memory",
        "synthetic-root",
        action="delete",
        preview_token=preview["preview_token"],
        principal=_PRINCIPAL,
        confirm=True,
        engine=engine,
    )

    assert result["deleted"] == ["synthetic-root"]
    assert result["preserved"] == (["synthetic-derived"] if owner == "same" else [])
    assert result["retracted"] == ([] if owner == "same" else ["synthetic-derived"])
    with factory() as session:
        derived = session.get(MemoryItem, "synthetic-derived")
        assert derived.content == "synthetic independently witnessed claim"
        assert derived.status == ("active" if owner == "same" else "retracted")
        assert session.get(RawDocument, "synthetic-independent") is not None


@pytest.mark.parametrize("source_kind", ["candidate", "chunk"])
@pytest.mark.parametrize(
    "parent_state",
    [
        "foreign_user",
        "foreign_tenant",
        "foreign_agent",
        "ownerless",
        "missing",
        "memory_alias",
        "archived",
        "retired",
    ],
)
def test_untrusted_support_parent_requires_review_instead_of_deletion(
    param_env, source_kind, parent_state
):
    factory, engine = param_env
    _seed_edge_only_support(factory, source_kind, "same")
    with factory() as session:
        parent = session.get(RawDocument, "synthetic-independent")
        if parent_state in {"missing", "memory_alias", "archived", "retired"}:
            session.delete(parent)
            if parent_state != "missing":
                session.add(
                    MemoryItem(
                        id=parent.id,
                        content=parent.content,
                        user_id=parent.user_id,
                        tenant_id=parent.tenant_id,
                        agent_id=parent.agent_id,
                        status="archived" if parent_state == "archived" else "active",
                        lifecycle_status="retired" if parent_state == "retired" else "active",
                    )
                )
        else:
            field = {
                "foreign_user": "user_id",
                "foreign_tenant": "tenant_id",
                "foreign_agent": "agent_id",
                "ownerless": "user_id",
            }[parent_state]
            setattr(parent, field, None if parent_state == "ownerless" else "synthetic-stranger")
            session.add(parent)
        session.commit()

    preview = preview_deletion("memory", "synthetic-root", principal=_PRINCIPAL, engine=engine)

    assert {row["id"]: row["disposition"] for row in preview["affected"]} == {
        "synthetic-derived": "review_required"
    }
    result = apply_deletion(
        "memory",
        "synthetic-root",
        action="delete",
        preview_token=preview["preview_token"],
        principal=_PRINCIPAL,
        confirm=True,
        engine=engine,
    )

    assert result["deleted"] == ["synthetic-root"]
    assert result["retracted"] == ["synthetic-derived"]
    assert result["preserved"] == []
    assert result["review_required"] == ["synthetic-derived"]
    with factory() as session:
        derived = session.get(MemoryItem, "synthetic-derived")
        assert derived.content == "synthetic independently witnessed claim"
        assert derived.status == "retracted"


@pytest.mark.parametrize("source_kind", ["candidate", "chunk"])
@pytest.mark.parametrize(
    ("parent_state", "change"),
    [
        ("same", "content"),
        ("same", "owner"),
        ("foreign", "content"),
        ("foreign", "owner"),
        ("ownerless", "content"),
        ("missing", "appearance"),
    ],
)
def test_support_parent_change_invalidates_confirmation(
    param_env, source_kind, parent_state, change
):
    factory, engine = param_env
    _seed_edge_only_support(factory, source_kind, "same")
    with factory() as session:
        parent = session.get(RawDocument, "synthetic-independent")
        if parent_state == "missing":
            session.delete(parent)
        else:
            if parent_state == "foreign":
                parent.user_id = "synthetic-stranger"
            elif parent_state == "ownerless":
                parent.user_id = None
            session.add(parent)
        session.commit()
    preview = preview_deletion("memory", "synthetic-root", principal=_PRINCIPAL, engine=engine)

    with factory() as session:
        parent = session.get(RawDocument, "synthetic-independent")
        if change == "appearance":
            parent = RawDocument(
                id="synthetic-independent",
                source_type="synthetic",
                source_id="synthetic-independent",
                url="",
                title="Synthetic newly found parent",
                content="synthetic independently witnessed claim",
                content_hash="synthetic-new-parent-hash",
                user_id=_PRINCIPAL.user_id,
                tenant_id=_PRINCIPAL.tenant_id,
                agent_id=_PRINCIPAL.agent_id,
            )
        elif change == "owner":
            parent.user_id = "synthetic-changed-owner"
        else:
            parent.content = "synthetic changed parent text"
        session.add(parent)
        session.commit()

    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "memory",
            "synthetic-root",
            action="delete",
            preview_token=preview["preview_token"],
            principal=_PRINCIPAL,
            confirm=True,
            engine=engine,
        )

    with factory() as session:
        assert session.get(MemoryItem, "synthetic-root").status == "active"
        assert session.get(MemoryItem, "synthetic-derived").status == "active"


@pytest.mark.parametrize("source_kind", ["candidate", "chunk"])
def test_edge_only_support_change_invalidates_confirmation(param_env, source_kind):
    factory, engine = param_env
    _seed_edge_only_support(factory, source_kind, "same")
    preview = preview_deletion("memory", "synthetic-root", principal=_PRINCIPAL, engine=engine)
    with factory() as session:
        model = MemoryCandidate if source_kind == "candidate" else DocumentChunk
        support = session.get(model, "synthetic-support")
        if source_kind == "candidate":
            support.summary = "synthetic changed candidate"
        else:
            support.text = "synthetic changed chunk"
        session.add(support)
        session.commit()

    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "memory",
            "synthetic-root",
            action="delete",
            preview_token=preview["preview_token"],
            principal=_PRINCIPAL,
            confirm=True,
            engine=engine,
        )

    with factory() as session:
        assert session.get(MemoryItem, "synthetic-root").status == "active"
        assert session.get(MemoryItem, "synthetic-derived").status == "active"
