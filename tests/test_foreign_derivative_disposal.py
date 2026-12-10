"""Deletion scope checks cover raw sources and all linked auxiliary rows."""

import pytest
from fastapi import HTTPException

from lantai.core.acl import Principal
from lantai.models.tables import (
    ConversationJob,
    ConversationMessage,
    DocumentChunk,
    MemoryAuditEvent,
    MemoryCandidate,
    MemoryItem,
    RawDocument,
)
from lantai.services.deletion_service import apply_deletion, preview_deletion
from lantai.storage.fts import sync_fts


def test_document_source_finds_message_or_document_memory_backreferences(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(
            RawDocument(
                id="doc-root",
                user_id="owner",
                source_type="test",
                source_id="synthetic",
                url="",
                title="合成",
                content_hash="doc-root-hash",
                content="合成原文",
            )
        )
        session.add(
            ConversationMessage(
                id="message-root",
                user_id="owner",
                host_id="test",
                conversation_id="synthetic",
                source_message_id="synthetic",
                role="user",
                content="合成消息",
                content_hash="synthetic-hash",
            )
        )
        for ident, ref in (("doc-memory", "doc-root"), ("message-memory", "message-root")):
            item = MemoryItem(
                id=ident, user_id="owner", content="推导结论", source_ids=[ref], status="active"
            )
            session.add(item)
            sync_fts(session, ident, item.content)
        session.commit()
    owner = Principal(user_id="owner")
    doc = preview_deletion("document", "doc-root", principal=owner)
    msg = preview_deletion("message", "message-root", principal=owner)
    assert [row["id"] for row in doc["affected"]] == ["doc-memory"]
    assert [row["id"] for row in msg["affected"]] == ["message-memory"]


def test_document_candidate_owner_fully_matches_before_delete(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(
            RawDocument(
                id="doc",
                user_id="owner",
                source_type="test",
                source_id="synthetic",
                url="",
                title="合成",
                content_hash="doc-hash",
                content="",
            )
        )
        session.add(
            DocumentChunk(
                id="same-user-different-agent",
                document_id="doc",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-b",
                chunk_index=0,
                text="",
            )
        )
        session.add(
            MemoryCandidate(
                id="same-user-different-agent-candidate",
                document_id="doc",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-b",
            )
        )
        session.commit()
    owner = Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a")
    with pytest.raises(HTTPException) as denied:
        preview_deletion("document", "doc", principal=owner)
    assert denied.value.status_code == 403
    with factory() as session:
        assert session.get(RawDocument, "doc") is not None
        assert session.get(DocumentChunk, "same-user-different-agent") is not None
        assert session.get(MemoryCandidate, "same-user-different-agent-candidate") is not None


def test_source_deletion_confirmation_binds_message_root_and_job(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(
            ConversationMessage(
                id="msg",
                user_id="owner",
                host_id="test",
                conversation_id="synthetic",
                source_message_id="synthetic",
                role="user",
                content="initial",
                content_hash="synthetic",
            )
        )
        session.add(ConversationJob(id="job", message_id="msg", status="pending"))
        session.commit()
    owner = Principal(user_id="owner")
    preview = preview_deletion("message", "msg", principal=owner)
    with factory() as session:
        row = session.get(ConversationJob, "job")
        row.reason_code = "changed"
        session.add(row)
        session.commit()
    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "message",
            "msg",
            action="retract",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=owner,
        )
    with factory() as session:
        assert session.get(ConversationMessage, "msg").status == "stored"
        assert session.get(ConversationJob, "job").reason_code == "changed"


def test_invalid_declared_independent_source_stays_review_required(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(MemoryItem(id="root", user_id="owner", content="原文"))
        session.add(
            MemoryItem(
                id="derived",
                user_id="owner",
                content="推导",
                source_ids=["root"],
                provenance={"independent_source_ids": ["unknown"]},
            )
        )
        session.commit()
    report = preview_deletion("memory", "root", principal=Principal(user_id="owner"))
    assert report["affected"][0]["disposition"] == "review_required"
    assert report["affected"][0]["independent_source_ids"] == []


def test_agent_scope_mismatch_blocks_derived_disposal(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(
            MemoryItem(
                id="root", user_id="owner", tenant_id="tenant", agent_id="agent-a", content="原文"
            )
        )
        session.add(
            MemoryItem(
                id="derived",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-b",
                content="推导",
                source_ids=["root"],
            )
        )
        session.commit()
    with pytest.raises(HTTPException) as denied:
        preview_deletion(
            "memory",
            "root",
            principal=Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a"),
        )
    assert denied.value.status_code == 403
    with factory() as session:
        assert session.get(MemoryItem, "root") is not None
        assert session.get(MemoryItem, "derived").status == "active"


def _extracted_message(engine, principal, source_message_id="source-1"):
    from lantai.services.conversation_consumer import process_next_conversation_job
    from lantai.services.conversation_service import MessageStore

    store = MessageStore(engine)
    receipt = store.capture(
        principal,
        {
            "host_id": "synthetic-host",
            "conversation_id": "synthetic-conversation",
            "source_message_id": source_message_id,
            "role": "user",
            "content": "记住：合成测试的备用门牌是青禾路三号。",
        },
    )
    result = process_next_conversation_job(engine=engine)
    assert result["status"] == "completed"
    return store, receipt["message_id"], result["candidate_id"]


def test_extracted_message_deletion_clears_raw_candidate_and_pending_proposal(param_env):
    from sqlmodel import select

    from lantai.evolution.promoter import apply_proposal
    from lantai.models.tables import MemoryProposal

    factory, engine = param_env
    principal = Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a")
    store, message_id, candidate_id = _extracted_message(engine, principal)
    with factory() as session:
        candidate = session.get(MemoryCandidate, candidate_id)
        document_id = candidate.document_id
        session.add(
            MemoryProposal(
                id="message-proposal",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-a",
                proposal_type="add",
                candidate_id=candidate_id,
                evidence_ids=[candidate_id],
                status="approved",
                proposed_patch={"content": candidate.summary},
            )
        )
        session.commit()

    preview = preview_deletion("message", message_id, principal=principal)
    apply_deletion(
        "message",
        message_id,
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )

    assert store.get(principal, message_id)["content"] == ""
    with factory() as session:
        proposal = session.get(MemoryProposal, "message-proposal")
        residue = {
            "raw_document": session.get(RawDocument, document_id) is not None,
            "candidate": session.get(MemoryCandidate, candidate_id) is not None,
            "proposal_content": bool(proposal.proposed_patch),
        }
        assert residue == {"raw_document": False, "candidate": False, "proposal_content": False}
        assert proposal.status == "rejected"
        assert session.exec(select(MemoryItem)).all() == []
    assert apply_proposal("message-proposal", principal=principal)["ok"] is False


def test_agent_cannot_delete_another_agents_source(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(
            MemoryItem(
                id="other-agent-root",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-b",
                content="synthetic other agent source",
            )
        )
        session.commit()
    with pytest.raises(HTTPException) as denied:
        preview_deletion(
            "memory",
            "other-agent-root",
            principal=Principal(
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-a",
            ),
        )
    assert denied.value.status_code == 403


def test_declared_witness_change_invalidates_confirmation(param_env):
    factory, _ = param_env
    with factory() as session:
        session.add(MemoryItem(id="root", user_id="owner", content="synthetic source"))
        session.add(
            MemoryItem(
                id="derived",
                user_id="owner",
                content="synthetic deduction",
                source_ids=["root"],
                provenance={"independent_source_ids": ["witness"]},
            )
        )
        session.add(
            MemoryItem(
                id="witness",
                user_id="owner",
                content="synthetic witness",
                status="retracted",
            )
        )
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "root", principal=principal)
    assert preview["affected"][0]["disposition"] == "review_required"
    with factory() as session:
        witness = session.get(MemoryItem, "witness")
        witness.status = "active"
        session.add(witness)
        session.commit()
    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "memory",
            "root",
            action="delete",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    with factory() as session:
        assert session.get(MemoryItem, "root") is not None
        assert session.get(MemoryItem, "derived").status == "active"


@pytest.mark.parametrize("blocker", ["owner_unknown", "owner_mismatch", "shared_source"])
def test_message_deletion_lists_unsafe_raw_copy_and_writes_nothing(param_env, blocker):
    factory, engine = param_env
    principal = Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a")
    store, message_id, candidate_id = _extracted_message(engine, principal)
    with factory() as session:
        document_id = session.get(MemoryCandidate, candidate_id).document_id
        document = session.get(RawDocument, document_id)
        if blocker == "shared_source":
            session.add(
                MemoryCandidate(
                    id="independent-candidate",
                    document_id=document_id,
                    user_id="owner",
                    tenant_id="tenant",
                    agent_id="agent-a",
                    summary="independent synthetic occurrence",
                    provenance={"source_ids": ["independent-message"]},
                )
            )
        else:
            document.user_id = None if blocker == "owner_unknown" else "stranger"
            session.add(document)
        session.commit()
    preview = preview_deletion("message", message_id, principal=principal)
    assert preview["blocked"] is True
    assert {"kind": "document", "id": document_id, "reason": blocker} in preview["blockers"]
    assert all("content" not in artifact for artifact in preview["artifacts"])
    with pytest.raises(HTTPException) as refused:
        apply_deletion(
            "message",
            message_id,
            action="delete",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    assert refused.value.status_code == 409
    assert store.get(principal, message_id)["status"] == "stored"
    with factory() as session:
        assert session.get(RawDocument, document_id) is not None
        assert session.get(MemoryCandidate, candidate_id) is not None


def test_message_removal_disposes_memory_linked_only_through_raw_copy(param_env):
    factory, engine = param_env
    principal = Principal(user_id="owner", tenant_id="tenant", agent_id="agent-a")
    _, message_id, candidate_id = _extracted_message(engine, principal)
    with factory() as session:
        document_id = session.get(MemoryCandidate, candidate_id).document_id
        session.add(
            MemoryItem(
                id="raw-copy-derived",
                user_id="owner",
                tenant_id="tenant",
                agent_id="agent-a",
                content="synthetic copied-source deduction",
                source_ids=[document_id],
            )
        )
        session.commit()
    preview = preview_deletion("message", message_id, principal=principal)
    assert [row["id"] for row in preview["affected"]] == ["raw-copy-derived"]
    apply_deletion(
        "message",
        message_id,
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    with factory() as session:
        assert session.get(MemoryItem, "raw-copy-derived") is None


def test_evidence_copies_removed_for_disposed_memories_and_independent_copy_preserved(param_env):
    from lantai.models.tables import Evidence

    factory, _ = param_env
    with factory() as session:
        for ident, refs, content in (
            ("root", [], "same synthetic source"),
            ("derived", ["root"], "synthetic deduction"),
            ("independent", [], "same synthetic source"),
            ("safe", ["root", "independent"], "same synthetic source"),
        ):
            session.add(MemoryItem(id=ident, user_id="owner", content=content, source_ids=refs))
            session.add(
                Evidence(
                    id="evidence-" + ident,
                    user_id="owner",
                    source_memory_id=ident,
                    evidence_type="synthetic",
                    content=content,
                )
            )
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "root", principal=principal)
    result = apply_deletion(
        "memory",
        "root",
        action="retract",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    assert result["preserved"] == ["safe"]
    with factory() as session:
        assert session.get(Evidence, "evidence-root") is None
        assert session.get(Evidence, "evidence-derived") is None
        assert session.get(Evidence, "evidence-safe") is not None
        assert session.get(Evidence, "evidence-independent") is not None


@pytest.mark.parametrize("change", ["proposal_content", "proposal_target", "evidence_content"])
def test_linked_payload_change_invalidates_confirmation(param_env, change):
    from lantai.models.tables import Evidence, MemoryProposal

    factory, _ = param_env
    with factory() as session:
        session.add(MemoryItem(id="root", user_id="owner", content="synthetic source"))
        session.add(
            MemoryProposal(
                id="linked-proposal",
                user_id="owner",
                proposal_type="add",
                status="approved",
                evidence_ids=["root"],
                proposed_patch={"content": "synthetic pending deduction"},
            )
        )
        session.add(
            Evidence(
                id="linked-evidence",
                user_id="owner",
                source_memory_id="root",
                evidence_type="synthetic",
                content="synthetic copied source",
            )
        )
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "root", principal=principal)
    with factory() as session:
        if change == "evidence_content":
            row = session.get(Evidence, "linked-evidence")
            row.content = "changed synthetic evidence"
        else:
            row = session.get(MemoryProposal, "linked-proposal")
            if change == "proposal_content":
                row.proposed_patch = {"content": "changed synthetic pending deduction"}
            else:
                row.target_memory_id = "changed-target"
        session.add(row)
        session.commit()
    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "memory",
            "root",
            action="delete",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    with factory() as session:
        assert session.get(MemoryItem, "root") is not None


@pytest.mark.parametrize("copy_kind", ["proposal", "evidence"])
def test_unattributed_linked_copy_blocks_all_writes(param_env, copy_kind):
    from lantai.models.tables import Evidence, MemoryProposal

    factory, _ = param_env
    with factory() as session:
        session.add(MemoryItem(id="root", user_id="owner", content="synthetic source"))
        row = (
            MemoryProposal(
                id="unknown-copy",
                proposal_type="add",
                status="approved",
                evidence_ids=["root"],
                proposed_patch={"content": "synthetic proposal copy"},
            )
            if copy_kind == "proposal"
            else Evidence(
                id="unknown-copy",
                source_memory_id="root",
                evidence_type="synthetic",
                content="synthetic evidence copy",
            )
        )
        session.add(row)
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("memory", "root", principal=principal)
    assert preview["blockers"] == [
        {
            "kind": copy_kind,
            "id": "unknown-copy",
            "reason": "owner_unknown",
        }
    ]
    with pytest.raises(HTTPException) as refused:
        apply_deletion(
            "memory",
            "root",
            action="delete",
            confirm=True,
            preview_token=preview["preview_token"],
            principal=principal,
        )
    assert refused.value.status_code == 409
    with factory() as session:
        assert session.get(MemoryItem, "root") is not None
        copy = session.get(type(row), "unknown-copy")
        assert copy.status in {"approved", "active"}


def test_pending_proposal_alone_requires_preview_for_legacy_http_delete(param_env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lantai.api import routes_terminal
    from lantai.core.auth import get_current_user
    from lantai.models.tables import MemoryProposal

    factory, _ = param_env
    with factory() as session:
        session.add(MemoryItem(id="root", user_id="owner", content="synthetic source"))
        session.add(
            MemoryProposal(
                id="waiting-proposal",
                user_id="owner",
                proposal_type="add",
                status="approved",
                evidence_ids=["root"],
                proposed_patch={"content": "synthetic pending deduction"},
            )
        )
        session.commit()
    monkeypatch.setattr(routes_terminal, "get_session", factory)
    app = FastAPI()
    app.include_router(routes_terminal.router)
    app.dependency_overrides[get_current_user] = lambda: Principal(user_id="owner")
    with TestClient(app) as client:
        response = client.delete("/terminal/memory/root")
    assert response.status_code == 409
    assert response.json()["detail"]["artifacts"] == [
        {
            "kind": "proposal",
            "id": "waiting-proposal",
            "disposition": "invalidate",
            "reason": "",
        }
    ]
    with factory() as session:
        assert session.get(MemoryItem, "root") is not None
        assert session.get(MemoryProposal, "waiting-proposal").status == "approved"


def test_document_candidate_proposal_cannot_restore_deleted_content(param_env):
    from lantai.evolution.promoter import apply_proposal
    from lantai.models.tables import MemoryProposal

    factory, _ = param_env
    with factory() as session:
        session.add(
            RawDocument(
                id="document",
                user_id="owner",
                source_type="synthetic",
                source_id="fixture",
                url="",
                title="synthetic",
                content_hash="synthetic-document-hash",
                content="synthetic source",
            )
        )
        session.add(
            MemoryCandidate(
                id="candidate",
                document_id="document",
                user_id="owner",
                summary="synthetic summary",
            )
        )
        session.add(
            MemoryProposal(
                id="document-proposal",
                user_id="owner",
                proposal_type="add",
                status="approved",
                candidate_id="candidate",
                proposed_patch={"content": "synthetic summary"},
            )
        )
        session.commit()
    principal = Principal(user_id="owner")
    preview = preview_deletion("document", "document", principal=principal)
    assert {row["kind"] for row in preview["artifacts"]} == {"candidate", "proposal"}
    apply_deletion(
        "document",
        "document",
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
        principal=principal,
    )
    with factory() as session:
        assert session.get(RawDocument, "document") is None
        assert session.get(MemoryCandidate, "candidate") is None
        proposal = session.get(MemoryProposal, "document-proposal")
        assert proposal.status == "rejected" and proposal.proposed_patch == {}
    assert apply_proposal("document-proposal", principal=principal)["ok"] is False
