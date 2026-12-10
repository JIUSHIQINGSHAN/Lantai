"""Identifier-bound privacy deletion of feedback and conflict copies."""

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from lantai.core.auth import Principal
from lantai.eval.delete_residue import scan_residue
from lantai.models.tables import (
    ConflictEvent,
    Evidence,
    MemoryAuditEvent,
    MemoryCheckpoint,
    MemoryItem,
    MemoryProposal,
    MemoryUsageFeedback,
)
from lantai.services.deletion_service import apply_deletion, preview_deletion
from lantai.storage.fts import sync_fts

_MARKER = "SYNTHETIC-DELETE-RESIDUE-49F82E"
_OWNER = Principal(user_id="synthetic-owner")


def _seed_memory(factory, *, memory_id="synthetic-memory", content=_MARKER):
    with factory() as session:
        session.add(MemoryItem(id=memory_id, user_id=_OWNER.user_id, content=content))
        sync_fts(session, memory_id, content)
        session.commit()


def _seed_copy(factory, kind, *, copy_id="synthetic-copy", memory_id="synthetic-memory"):
    with factory() as session:
        if kind == "feedback":
            row = MemoryUsageFeedback(id=copy_id, memory_id=memory_id, query=_MARKER)
        else:
            row = ConflictEvent(
                id=copy_id,
                memory_id=memory_id,
                incoming_ref=_MARKER,
                detail={"nested": [{"value": _MARKER}]},
            )
        session.add(row)
        session.commit()


def _delete(engine, entry):
    if entry == "internal":
        from lantai.evolution.promoter import delete_memory

        return delete_memory("synthetic-memory", principal=_OWNER)
    preview = preview_deletion("memory", "synthetic-memory", principal=_OWNER, engine=engine)
    return apply_deletion(
        "memory",
        "synthetic-memory",
        action="delete",
        preview_token=preview["preview_token"],
        principal=_OWNER,
        confirm=True,
        engine=engine,
    )


@pytest.mark.parametrize("copy_kind", ["feedback", "conflict"])
def test_confirmed_memory_delete_clears_identifier_bound_copies(param_env, copy_kind):
    factory, engine = param_env
    _seed_memory(factory)
    _seed_copy(factory, copy_kind)
    preview = preview_deletion("memory", "synthetic-memory", principal=_OWNER, engine=engine)

    result = apply_deletion(
        "memory",
        "synthetic-memory",
        action="delete",
        preview_token=preview["preview_token"],
        principal=_OWNER,
        confirm=True,
        engine=engine,
    )

    assert result["ok"]
    assert scan_residue(engine, [_MARKER]) == []
    with factory() as session:
        audit = session.exec(select(MemoryAuditEvent)).one()
        assert audit.content_len == len(_MARKER)
        assert len(audit.content_hash) == 64
        assert _MARKER not in audit.model_dump_json()


@pytest.mark.parametrize(
    "copy_kind", ["feedback", "conflict", "evidence", "proposal", "checkpoint"]
)
def test_internal_memory_delete_clears_own_copies(param_env, copy_kind):
    from lantai.evolution.promoter import delete_memory

    factory, engine = param_env
    _seed_memory(factory)
    if copy_kind in {"feedback", "conflict"}:
        _seed_copy(factory, copy_kind)
    else:
        with factory() as session:
            if copy_kind == "evidence":
                row = Evidence(
                    id="synthetic-copy",
                    user_id=_OWNER.user_id,
                    source_memory_id="synthetic-memory",
                    evidence_type="synthetic",
                    content=_MARKER,
                )
            elif copy_kind == "proposal":
                row = MemoryProposal(
                    id="synthetic-copy",
                    user_id=_OWNER.user_id,
                    target_memory_id="synthetic-memory",
                    proposal_type="update",
                    reason=_MARKER,
                    proposed_patch={"content": _MARKER},
                    provenance={"nested": [{"content": _MARKER}]},
                    decision_reason=_MARKER,
                )
            else:
                row = MemoryCheckpoint(
                    id="synthetic-copy",
                    memory_id="synthetic-memory",
                    version=1,
                    before={"content": _MARKER},
                    after={"content": _MARKER},
                )
            session.add(row)
            session.commit()

    result = delete_memory("synthetic-memory", principal=_OWNER)

    assert result["ok"]
    assert scan_residue(engine, [_MARKER]) == []


@pytest.mark.parametrize("entry", ["confirmed", "internal"])
def test_add_origin_proposal_reached_through_checkpoint_is_sanitized(param_env, entry):
    factory, engine = param_env
    _seed_memory(factory)
    with factory() as session:
        session.add(
            MemoryProposal(
                id="synthetic-origin-proposal",
                user_id=_OWNER.user_id,
                proposal_type="add",
                status="applied",
                proposed_patch={"content": _MARKER},
                reason=_MARKER,
            )
        )
        session.add(
            MemoryCheckpoint(
                id="synthetic-checkpoint",
                memory_id="synthetic-memory",
                version=1,
                proposal_id="synthetic-origin-proposal",
                after={"content": _MARKER},
            )
        )
        session.commit()

    if entry == "internal":
        from lantai.evolution.promoter import delete_memory

        result = delete_memory("synthetic-memory", principal=_OWNER)
    else:
        preview = preview_deletion("memory", "synthetic-memory", principal=_OWNER, engine=engine)
        result = apply_deletion(
            "memory",
            "synthetic-memory",
            action="delete",
            preview_token=preview["preview_token"],
            principal=_OWNER,
            confirm=True,
            engine=engine,
        )

    assert result["ok"]
    assert scan_residue(engine, [_MARKER]) == []
    with factory() as session:
        proposal = session.get(MemoryProposal, "synthetic-origin-proposal")
        assert proposal.status == "applied"
        assert (proposal.proposed_patch, proposal.reason, proposal.provenance) == ({}, "", {})


@pytest.mark.parametrize("copy_kind", ["feedback", "conflict", "checkpoint"])
@pytest.mark.parametrize("change", ["insert", "update"])
def test_relevant_child_changes_invalidate_confirmation(param_env, copy_kind, change):
    factory, engine = param_env
    _seed_memory(factory)
    if copy_kind != "checkpoint":
        _seed_copy(factory, copy_kind)
    else:
        with factory() as session:
            session.add(
                MemoryCheckpoint(
                    id="synthetic-copy", memory_id="synthetic-memory", version=1, after={}
                )
            )
            session.commit()
    preview = preview_deletion("memory", "synthetic-memory", principal=_OWNER, engine=engine)
    if change == "insert" and copy_kind != "checkpoint":
        _seed_copy(factory, copy_kind, copy_id="synthetic-later-copy")
    else:
        model = {
            "feedback": MemoryUsageFeedback,
            "conflict": ConflictEvent,
            "checkpoint": MemoryCheckpoint,
        }[copy_kind]
        with factory() as session:
            if change == "insert":
                row = MemoryCheckpoint(
                    id="synthetic-later-copy", memory_id="synthetic-memory", version=2
                )
            else:
                row = session.get(model, "synthetic-copy")
            if copy_kind == "feedback":
                row.query = "synthetic changed query"
            elif copy_kind == "conflict":
                row.detail = {"nested": {"reason": "synthetic changed detail"}}
            else:
                row.after = {"content": "synthetic changed checkpoint"}
            session.add(row)
            session.commit()

    with pytest.raises(ValueError, match="preview changed"):
        apply_deletion(
            "memory",
            "synthetic-memory",
            action="delete",
            preview_token=preview["preview_token"],
            principal=_OWNER,
            confirm=True,
            engine=engine,
        )
    with factory() as session:
        assert session.get(MemoryItem, "synthetic-memory").content == _MARKER
        assert session.exec(select(MemoryAuditEvent)).all() == []


@pytest.mark.parametrize("entry", ["confirmed", "internal"])
def test_copy_delete_error_rolls_back_memory_fts_and_audit(param_env, entry):
    factory, engine = param_env
    _seed_memory(factory)
    _seed_copy(factory, "feedback")
    _seed_copy(factory, "conflict", copy_id="synthetic-conflict")
    before = scan_residue(engine, [_MARKER])
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_copy_delete BEFORE DELETE ON memoryusagefeedback "
            "BEGIN SELECT RAISE(ABORT, 'synthetic copy deletion failure'); END"
        )

    if entry == "internal":
        result = _delete(engine, entry)
        assert not result["ok"] and "rolled back" in result["reason"]
    else:
        with pytest.raises(IntegrityError, match="synthetic copy deletion failure"):
            _delete(engine, entry)

    assert scan_residue(engine, [_MARKER]) == before
    with factory() as session:
        assert session.get(MemoryItem, "synthetic-memory").content == _MARKER
        assert session.exec(select(MemoryAuditEvent)).all() == []
        assert session.connection().exec_driver_sql("SELECT count(*) FROM memory_fts").scalar() == 1


@pytest.mark.parametrize("entry", ["confirmed", "internal"])
@pytest.mark.parametrize("copy_owner", [None, "synthetic-stranger"])
def test_unknown_or_foreign_independent_copy_blocks_entire_delete(param_env, entry, copy_owner):
    factory, engine = param_env
    _seed_memory(factory)
    _seed_copy(factory, "feedback")
    with factory() as session:
        session.add(
            Evidence(
                id="synthetic-evidence",
                user_id=copy_owner,
                source_memory_id="synthetic-memory",
                evidence_type="synthetic",
                content=_MARKER,
            )
        )
        session.commit()
    before = scan_residue(engine, [_MARKER])

    if entry == "internal":
        result = _delete(engine, entry)
        assert not result["ok"] and "owner" in result["reason"]
    else:
        with pytest.raises(HTTPException) as denied:
            _delete(engine, entry)
        assert denied.value.status_code == 409

    assert scan_residue(engine, [_MARKER]) == before
    with factory() as session:
        assert session.exec(select(MemoryAuditEvent)).all() == []


@pytest.mark.parametrize("entry", ["confirmed", "internal"])
def test_matching_text_without_identifier_link_is_preserved(param_env, entry):
    factory, engine = param_env
    _seed_memory(factory)
    _seed_memory(factory, memory_id="synthetic-unrelated", content=_MARKER)
    _seed_copy(factory, "feedback")
    _seed_copy(
        factory, "feedback", copy_id="synthetic-unrelated-feedback", memory_id="synthetic-unrelated"
    )

    assert _delete(engine, entry)["ok"]

    with factory() as session:
        assert session.get(MemoryUsageFeedback, "synthetic-copy") is None
        assert session.get(MemoryItem, "synthetic-unrelated").content == _MARKER
        assert session.get(MemoryUsageFeedback, "synthetic-unrelated-feedback").query == _MARKER


def test_standalone_retract_preserves_feedback_and_conflict_rows(param_env):
    from lantai.services.record_ops_service import retract_memory

    factory, _ = param_env
    _seed_memory(factory)
    _seed_copy(factory, "feedback")
    _seed_copy(factory, "conflict", copy_id="synthetic-conflict")

    assert retract_memory(
        "synthetic-memory", reason="synthetic visibility control", actor=_OWNER.user_id
    )["ok"]

    with factory() as session:
        assert session.get(MemoryItem, "synthetic-memory").status == "retracted"
        assert session.get(MemoryUsageFeedback, "synthetic-copy").query == _MARKER
        assert session.get(ConflictEvent, "synthetic-conflict").incoming_ref == _MARKER


def test_shared_copy_helpers_use_only_explicit_identifiers(param_env):
    from lantai.storage.memory_copies import invalidate_deleted_source_proposal, memory_copy_rows

    factory, _ = param_env
    with factory() as session:
        session.add(
            Evidence(
                id="synthetic-evidence",
                source_memory_id="synthetic-memory",
                evidence_type="synthetic",
                content=_MARKER,
                user_id=_OWNER.user_id,
            )
        )
        session.add_all(
            [
                MemoryProposal(
                    id="synthetic-linked-proposal",
                    proposal_type="add",
                    evidence_ids=["synthetic-evidence"],
                    reason=_MARKER,
                    status="approved",
                ),
                MemoryProposal(
                    id="synthetic-unrelated-proposal", proposal_type="add", reason=_MARKER
                ),
            ]
        )
        session.commit()
        rows = memory_copy_rows(session, {"synthetic-memory"})
        assert [row.id for row in rows["evidence"]] == ["synthetic-evidence"]
        assert [row.id for row in rows["proposal"]] == ["synthetic-linked-proposal"]
        invalidate_deleted_source_proposal(
            session, rows["proposal"][0], source_id="synthetic-memory", actor="synthetic-owner"
        )
        session.commit()
    with factory() as session:
        proposal = session.get(MemoryProposal, "synthetic-linked-proposal")
        assert proposal.status == "rejected" and proposal.reason == ""
        assert proposal.decided_by == "synthetic-owner" and proposal.decided_at is not None
        assert session.get(MemoryProposal, "synthetic-unrelated-proposal").reason == _MARKER


@pytest.mark.parametrize("entry", ["confirmed", "internal"])
def test_sql_commit_precedes_real_vector_cleanup(param_env, tmp_path, monkeypatch, entry):
    from lantai.core.settings import settings
    from lantai.retrieval import hybrid
    from lantai.storage.vector_store import ChromaVectorStore

    factory, engine = param_env
    _seed_memory(factory)
    _seed_copy(factory, "feedback")
    with monkeypatch.context() as patcher:
        patcher.setattr(settings, "CHROMADB_PATH", str(tmp_path / "synthetic-vectors"))
        store = ChromaVectorStore()
        store.add(["synthetic-memory"], [[1.0, 0.0]], [{"synthetic": True}])
        assert store.has("synthetic-memory")
        patcher.setattr(hybrid, "get_vector_store", lambda: store)
        assert _delete(engine, entry)["ok"]

    assert not store.has("synthetic-memory")
    assert scan_residue(engine, [_MARKER]) == []
    with factory() as session:
        audit = session.exec(select(MemoryAuditEvent)).one()
        assert audit.content_len == len(_MARKER) and len(audit.content_hash) == 64


@pytest.mark.parametrize("entry", ["confirmed", "internal"])
def test_postcommit_vector_failure_returns_pending_cleanup(param_env, monkeypatch, entry):
    from lantai.retrieval import hybrid

    factory, engine = param_env
    _seed_memory(factory)
    _seed_copy(factory, "feedback")

    class FailingExternalVectorStore:
        def delete(self, identifiers):
            with factory() as session:
                assert session.get(MemoryItem, "synthetic-memory") is None
                assert session.exec(select(MemoryAuditEvent)).one().action == "delete"
            raise OSError("synthetic vector storage unavailable")

    with monkeypatch.context() as patcher:
        patcher.setattr(hybrid, "get_vector_store", lambda: FailingExternalVectorStore())
        result = _delete(engine, entry)

    assert result["ok"]
    assert result["vector_cleanup_pending"] == ["synthetic-memory"]
    assert result["warnings"]
    assert scan_residue(engine, [_MARKER]) == []


def test_internal_delete_lock_timeout_returns_failure_then_can_retry(tmp_path, monkeypatch):
    from sqlmodel import Session, SQLModel, create_engine

    from lantai.evolution.promoter import delete_memory
    from lantai.storage import db
    from lantai.storage.fts import fts_has_row, init_fts

    engine = create_engine(
        f"sqlite:///{tmp_path / 'synthetic-lock.sqlite'}", connect_args={"timeout": 0.01}
    )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            SQLModel.metadata.create_all(connection)
        with engine.connect() as connection:
            init_fts(connection.connection.driver_connection)

        def factory():
            return Session(engine)

        _seed_memory(factory)
        with monkeypatch.context() as patcher:
            patcher.setattr(db, "get_session", factory)
            with engine.connect() as writer:
                writer.exec_driver_sql("BEGIN IMMEDIATE")
                result = delete_memory("synthetic-memory", principal=_OWNER)
                assert result["ok"] is False
                assert "locked" in result["reason"] and "rolled back" in result["reason"]
                writer.rollback()
            with factory() as session:
                assert session.get(MemoryItem, "synthetic-memory").content == _MARKER
                assert fts_has_row(session, "synthetic-memory")
                assert session.exec(select(MemoryAuditEvent)).all() == []
            assert delete_memory("synthetic-memory", principal=_OWNER) == {"ok": True}
            assert scan_residue(engine, [_MARKER]) == []
    finally:
        engine.dispose()


@pytest.mark.parametrize("later_failure", [False, True])
def test_internal_document_cascade_preserves_pending_vector_cleanup(
    param_env, monkeypatch, later_failure
):
    from lantai.models.tables import MemoryEdge, RawDocument
    from lantai.retrieval import hybrid
    from lantai.services.source_service import delete_document

    factory, engine = param_env
    memory_ids = ["synthetic-memory-a", "synthetic-memory-z"]
    for memory_id in memory_ids:
        _seed_memory(factory, memory_id=memory_id)
    with factory() as session:
        session.add(
            RawDocument(
                id="doc_synthetic",
                user_id=_OWNER.user_id,
                source_type="synthetic",
                source_id="synthetic",
                url="",
                title="Synthetic document",
                content="synthetic document source",
                content_hash="synthetic-hash",
            )
        )
        for memory_id in memory_ids:
            session.add(
                MemoryEdge(
                    id=f"synthetic-edge-{memory_id}",
                    source_memory_id="doc_synthetic",
                    target_memory_id=memory_id,
                    relation="extract",
                    user_id=_OWNER.user_id,
                )
            )
        session.commit()
    if later_failure:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER reject_later_memory BEFORE DELETE ON memoryitem "
                "WHEN OLD.id = 'synthetic-memory-z' "
                "BEGIN SELECT RAISE(ABORT, 'synthetic later deletion failure'); END"
            )

    class UnavailableVectorStore:
        def delete(self, identifiers):
            raise OSError("synthetic vector storage unavailable")

    with monkeypatch.context() as patcher:
        patcher.setattr(hybrid, "get_vector_store", lambda: UnavailableVectorStore())
        result = delete_document("doc_synthetic", principal=_OWNER)

    expected_deleted = memory_ids[:1] if later_failure else memory_ids
    assert result["ok"] is (not later_failure)
    assert result["deleted_memories"] == len(expected_deleted)
    assert result["vector_cleanup_pending"] == expected_deleted
    assert result["warnings"]
    with factory() as session:
        assert session.get(RawDocument, "doc_synthetic") is None
        for memory_id in expected_deleted:
            assert session.get(MemoryItem, memory_id) is None
        if later_failure:
            assert session.get(MemoryItem, memory_ids[-1]).content == _MARKER
