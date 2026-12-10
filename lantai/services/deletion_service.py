"""Preview and confirm source deletion with conservative derivative disposal."""

import hashlib
import json

from fastapi import HTTPException
from sqlmodel import delete, or_, select

from lantai.core.acl import ensure_can_delete
from lantai.core.time import utcnow
from lantai.models.tables import (
    ConflictEvent,
    ConversationJob,
    ConversationMessage,
    DocumentChunk,
    Evidence,
    MemoryCandidate,
    MemoryCheckpoint,
    MemoryEdge,
    MemoryItem,
    MemoryProposal,
    MemoryUsageFeedback,
    RawDocument,
)
from lantai.storage import db
from lantai.storage.fts import sync_fts
from lantai.storage.memory_copies import invalidate_deleted_source_proposal, memory_copy_rows

_KINDS = {"memory": MemoryItem, "document": RawDocument, "message": ConversationMessage}
_ARTIFACT_KINDS = {
    "document": RawDocument,
    "chunk": DocumentChunk,
    "candidate": MemoryCandidate,
    "proposal": MemoryProposal,
    "evidence": Evidence,
    "feedback": MemoryUsageFeedback,
    "conflict": ConflictEvent,
}


def _authorize(principal, row):
    if principal is None or (not principal.is_admin and not principal.user_id):
        raise HTTPException(403, "an authenticated identity is required")
    ensure_can_delete(
        principal,
        resource_user_id=row.user_id,
        resource_tenant_id=row.tenant_id,
        lane=getattr(row, "lane", None),
    )
    # A missing tenant is not a wildcard for this new destructive interface.
    if not principal.is_admin and (row.tenant_id or "") != (principal.tenant_id or ""):
        raise HTTPException(403, "resource belongs to another tenant")
    if not principal.is_admin and row.user_id != principal.user_id:
        raise HTTPException(403, "source owner is missing or does not match")
    if not principal.is_admin and (row.agent_id or "") != (principal.agent_id or ""):
        raise HTTPException(403, "resource belongs to another agent")


def _references(value) -> set[str]:
    if not isinstance(value, list):
        return {"<unknown-source>"}
    return {ref if isinstance(ref, str) and ref else "<unknown-source>" for ref in value}


def _same_owner(left, right) -> bool:
    return all(
        (getattr(left, key, None) or "") == (getattr(right, key, None) or "")
        for key in ("user_id", "tenant_id", "agent_id")
    )


def _origin_refs(row) -> set[str]:
    provenance = row.provenance if isinstance(row.provenance, dict) else {}
    refs = _references(provenance.get("source_ids", []))
    message_ref = provenance.get("conversation_message_id")
    if message_ref is not None:
        refs |= _references([message_ref])
    return refs


def _live(row) -> bool:
    if isinstance(row, MemoryItem):
        return row.status == "active" and row.lifecycle_status in {"active", "weakened"}
    if isinstance(row, ConversationMessage):
        return row.status == "stored"
    return isinstance(row, RawDocument)


def _preview(session, kind: str, source_id: str, principal) -> dict:
    if kind not in _KINDS:
        raise ValueError("source kind must be memory, document or message")
    root = session.get(_KINDS[kind], source_id)
    if root is None:
        raise HTTPException(404, "source not found")
    _authorize(principal, root)
    memories = {row.id: row for row in session.exec(select(MemoryItem)).all()}
    documents = {row.id: row for row in session.exec(select(RawDocument)).all()}
    messages = {row.id: row for row in session.exec(select(ConversationMessage)).all()}
    candidates = {row.id: row for row in session.exec(select(MemoryCandidate)).all()}
    chunks = {row.id: row for row in session.exec(select(DocumentChunk)).all()}
    artifact_rows = {}
    artifacts = {}

    def register(artifact_kind, row, reason="", *, owner=None):
        owner = row if owner is None else owner
        if not owner.user_id:
            reason = "owner_unknown"
        elif not _same_owner(owner, root):
            reason = "owner_mismatch"
        else:
            _authorize(principal, owner)
        key = (artifact_kind, row.id)
        artifact_rows[key] = row
        artifacts[key] = {
            "kind": artifact_kind,
            "id": row.id,
            "disposition": "blocked"
            if reason
            else ("invalidate" if artifact_kind == "proposal" else "delete"),
            "reason": reason,
        }

    document_ids, candidate_ids, chunk_ids = set(), set(), set()
    if kind == "document":
        children = [
            *[row for row in chunks.values() if row.document_id == source_id],
            *[row for row in candidates.values() if row.document_id == source_id],
        ]
        for child in children:
            _authorize(principal, child)
            if not _same_owner(child, root):
                raise HTTPException(403, "document child belongs to a different owner scope")
        document_ids.add(source_id)
    elif kind == "message":
        candidate_ids = {
            ident for ident, row in candidates.items() if source_id in _origin_refs(row)
        }
        document_ids = {candidates[ident].document_id for ident in candidate_ids}
        document_ids |= {
            ident
            for ident, row in documents.items()
            if row.source_id == f"conversation:{source_id}"
            or (
                isinstance(row.meta, dict) and row.meta.get("source") == f"conversation:{source_id}"
            )
        }
        for ident in sorted(document_ids):
            if ident not in documents:
                continue
            shared = any(
                row.document_id == ident
                and (row.id not in candidate_ids or _origin_refs(row) - {source_id})
                for row in candidates.values()
            )
            register("document", documents[ident], "shared_source" if shared else "")
    if kind in {"document", "message"}:
        for row in candidates.values():
            if row.document_id in document_ids or row.id in candidate_ids:
                shared = kind == "message" and (
                    row.id not in candidate_ids or bool(_origin_refs(row) - {source_id})
                )
                register("candidate", row, "shared_source" if shared else "")
        candidate_ids |= {row.id for row in candidates.values() if row.document_id in document_ids}
        for row in chunks.values():
            if row.document_id in document_ids:
                register("chunk", row)
                chunk_ids.add(row.id)
    premises = {source_id} | document_ids | candidate_ids | chunk_ids

    records = {**documents, **messages, **memories}
    sources = {
        ident: _references(memory.source_ids) | _origin_refs(memory)
        for ident, memory in memories.items()
    }
    edges = session.exec(select(MemoryEdge)).all()
    for edge in edges:
        if (
            edge.relation in {"supports", "refines", "derived_from", "extract"}
            and edge.target_memory_id in sources
        ):
            sources[edge.target_memory_id].add(edge.source_memory_id)

    # Edge refs and stored refs must use the same authoritative source IDs.
    raw_sources = {ident: set(refs) for ident, refs in sources.items()}
    for ident, refs in sources.items():
        memory = memories[ident]
        for ref in list(refs):
            candidate = candidates.get(ref)
            if candidate is not None and _same_owner(candidate, memory):
                document = documents.get(candidate.document_id)
                if document is not None and _same_owner(document, memory):
                    refs.discard(ref)
                    refs.add(candidate.document_id)
                refs |= _origin_refs(candidate)
            chunk = chunks.get(ref)
            if chunk is not None and _same_owner(chunk, memory):
                document = documents.get(chunk.document_id)
                if document is not None and _same_owner(document, memory):
                    refs.discard(ref)
                    refs.add(chunk.document_id)

    # Anything reachable from the removed premise cannot itself be an
    # independent witness, including a cyclic or indirectly dependent source.
    reachable = set(premises)
    while True:
        expanded = reachable | {ident for ident, refs in sources.items() if refs & reachable}
        if expanded == reachable:
            break
        reachable = expanded
    lost = set(premises)
    affected = {}
    while True:
        previous = set(lost)
        for ident, refs in sorted(sources.items()):
            if ident == source_id or ident in affected or not refs & lost:
                continue
            memory = memories[ident]
            _authorize(principal, memory)
            if not _same_owner(memory, root):
                raise HTTPException(403, "dependent resource has a different owner scope")
            provenance = memory.provenance if isinstance(memory.provenance, dict) else {}
            declared = _references(provenance.get("independent_source_ids", []))
            remaining = {
                ref
                for ref in refs - reachable
                if ref in records and _live(records[ref]) and _same_owner(memory, records[ref])
            }
            invalid_declared_witness = any(
                ref not in records
                or not _live(records[ref])
                or not _same_owner(memory, records[ref])
                for ref in declared
            )
            witnesses = {
                ref
                for ref in remaining
                if ref in declared
                or (
                    bool(memory.content.strip())
                    and memory.content.strip() == getattr(records[ref], "content", "").strip()
                )
            }
            if witnesses:
                disposition = "independently_supported"
            elif remaining or any(ref not in records for ref in refs) or invalid_declared_witness:
                disposition = "review_required"
                lost.add(ident)
            else:
                disposition = "unsupported"
                lost.add(ident)
            affected[ident] = {
                "id": ident,
                "content": memory.content,
                "status": memory.status,
                "disposition": disposition,
                "independent_source_ids": sorted(witnesses),
            }
        if lost == previous:
            break

    disposed_memories = {
        ident for ident, row in affected.items() if row["disposition"] != "independently_supported"
    }
    if kind == "memory":
        disposed_memories.add(source_id)
    copies = memory_copy_rows(session, disposed_memories)
    evidence = copies["evidence"]
    for row in evidence:
        register("evidence", row)
    # These legacy child tables have no independent ownership columns. Their
    # exact memory_id supplies the already-authorized authoritative owner.
    for artifact_kind in ("feedback", "conflict"):
        for row in copies[artifact_kind]:
            register(artifact_kind, row, owner=memories[row.memory_id])
    for row in copies["proposal"]:
        register("proposal", row)
    disposed_refs = premises | disposed_memories | {row.id for row in evidence}
    for row in session.exec(select(MemoryProposal)).all():
        if (
            row.candidate_id in candidate_ids
            or row.target_memory_id in disposed_memories
            or _references(row.evidence_ids) & disposed_refs
            or _origin_refs(row) & disposed_refs
        ):
            register("proposal", row)
    artifact_list = [artifacts[key] for key in sorted(artifacts)]
    blockers = [
        {"kind": row["kind"], "id": row["id"], "reason": row["reason"]}
        for row in artifact_list
        if row["disposition"] == "blocked"
    ]

    # Bind confirmation to source, topology, independent witnesses and row
    # contents. Recompute while holding the write lock before touching anything.
    relevant = reachable | {ref for ident in reachable for ref in sources.get(ident, set())}
    relevant |= {
        ref
        for ident in reachable
        if ident in memories
        for ref in _references(
            (
                memories[ident].provenance if isinstance(memories[ident].provenance, dict) else {}
            ).get("independent_source_ids", [])
        )
    }
    raw_relevant = {ref for ident in reachable for ref in raw_sources.get(ident, set())}
    # Untrusted parent rows remain relevant to confirmation even when their
    # child IDs must stay unresolved for conservative review.
    relevant |= {
        row.document_id
        for rows in (candidates, chunks)
        for ident, row in rows.items()
        if ident in raw_relevant
    }
    if kind == "document":
        raw_relevant.update(row.id for row in chunks.values() if row.document_id == source_id)
        raw_relevant.update(row.id for row in candidates.values() if row.document_id == source_id)
    jobs = (
        session.exec(select(ConversationJob).where(ConversationJob.message_id == source_id)).all()
        if kind == "message"
        else []
    )
    snapshot = {
        "kind": kind,
        "source_id": source_id,
        "records": [records[k].model_dump(mode="json") for k in sorted(relevant) if k in records],
        "jobs": [job.model_dump(mode="json") for job in sorted(jobs, key=lambda row: row.id)],
        "checkpoints": [
            checkpoint.model_dump(mode="json")
            for checkpoint in session.exec(
                select(MemoryCheckpoint)
                .where(MemoryCheckpoint.memory_id.in_(disposed_memories))
                .order_by(MemoryCheckpoint.id)
            )
        ],
        "candidates": [
            candidates[k].model_dump(mode="json") for k in sorted(raw_relevant) if k in candidates
        ],
        "chunks": [chunks[k].model_dump(mode="json") for k in sorted(raw_relevant) if k in chunks],
        "artifacts": [
            {"kind": key[0], "row": artifact_rows[key].model_dump(mode="json")}
            for key in sorted(artifact_rows)
        ],
        "blockers": blockers,
        "edges": [
            edge.model_dump(mode="json")
            for edge in sorted(edges, key=lambda e: e.id)
            if edge.source_memory_id in reachable or edge.target_memory_id in reachable
        ],
    }
    token = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    return {
        "source_kind": kind,
        "source_id": source_id,
        "preview_token": token,
        "affected": [affected[k] for k in sorted(affected)],
        "artifacts": artifact_list,
        "blocked": bool(blockers),
        "blockers": blockers,
        "rules": {
            "unsupported": "requested action",
            "independently_supported": "preserve",
            "review_required": "retract for review; never automatically delete",
        },
    }


def preview_deletion(kind: str, source_id: str, *, principal, engine=None) -> dict:
    """Read-only impact preview for a memory, document or captured message."""
    session_factory = (lambda: db.get_session()) if engine is None else lambda: db.Session(engine)
    with session_factory() as session:
        return _preview(session, kind, source_id, principal)


def require_preview_for_legacy_delete(kind: str, source_id: str, *, principal, engine=None) -> dict:
    """Keep older delete routes from bypassing derivative review."""
    preview = preview_deletion(kind, source_id, principal=principal, engine=engine)
    if preview["affected"] or preview["artifacts"]:
        raise HTTPException(
            409,
            detail={
                "message": "Derived conclusions are affected; review them before deletion.",
                "preview_endpoint": "/deletions/preview",
                "source_kind": kind,
                "source_id": source_id,
                "affected": preview["affected"],
                "artifacts": preview["artifacts"],
                "blocked": preview["blocked"],
                "blockers": preview["blockers"],
                "rules": preview["rules"],
            },
        )
    return preview


def delete_unaffected_source(kind: str, source_id: str, *, principal, engine=None) -> dict:
    """Bind a legacy route's empty impact preview to the locked deletion."""
    preview = require_preview_for_legacy_delete(kind, source_id, principal=principal, engine=engine)
    try:
        return apply_deletion(
            kind,
            source_id,
            action="delete",
            preview_token=preview["preview_token"],
            principal=principal,
            confirm=True,
            engine=engine,
        )
    except ValueError as exc:
        raise HTTPException(
            409,
            detail={
                "message": str(exc),
                "preview_endpoint": "/deletions/preview",
                "source_kind": kind,
                "source_id": source_id,
            },
        ) from exc


def apply_deletion(
    kind: str,
    source_id: str,
    *,
    action: str,
    preview_token: str,
    principal,
    confirm: bool = False,
    engine=None,
) -> dict:
    """Delete the source and dispose derivatives in one SQLite transaction."""
    if confirm is not True:
        raise ValueError("explicit confirmation is required")
    if action not in {"retract", "delete"}:
        raise ValueError("action must be retract or delete")
    from lantai.services.record_ops_service import (
        audit_event,
        purge_facts_for_memory,
        sync_vector_delete,
    )

    deleted, retracted, preserved = [], [], []
    vector_ids = set()
    session_factory = (lambda: db.get_session()) if engine is None else lambda: db.Session(engine)
    with session_factory() as session:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        preview = _preview(session, kind, source_id, principal)
        if not preview_token or preview_token != preview["preview_token"]:
            raise ValueError("preview changed; read a fresh preview before confirmation")
        if preview["blocked"]:
            raise HTTPException(
                409,
                detail={
                    "message": "Linked copies cannot be safely removed; no records were changed.",
                    "blockers": preview["blockers"],
                },
            )
        for row in preview["affected"]:
            ident, disposition = row["id"], row["disposition"]
            if disposition == "independently_supported":
                preserved.append(ident)
                continue
            item = session.get(MemoryItem, ident)
            purge_facts_for_memory(session, ident)
            sync_fts(session, ident, None)
            vector_ids.add(ident)
            audit_event(
                session,
                memory_id=ident,
                action="delete"
                if action == "delete" and disposition == "unsupported"
                else "retract",
                actor=principal.user_id or "",
                reason=f"source_deleted:{source_id}",
                content=item.content,
            )
            if action == "delete" and disposition == "unsupported":
                session.delete(item)
                deleted.append(ident)
            else:
                item.status = "retracted"
                item.version += 1
                item.updated_at = utcnow()
                session.add(item)
                retracted.append(ident)
        root = session.get(_KINDS[kind], source_id)
        if kind != "memory":
            audit_event(
                session,
                memory_id=source_id,
                action="delete",
                actor=principal.user_id or "",
                reason=f"confirmed_source_deletion:{kind}",
                content=root.content,
            )
        if kind == "memory":
            audit_event(
                session,
                memory_id=source_id,
                action="delete",
                actor=principal.user_id or "",
                reason="confirmed_source_deletion",
                content=root.content,
                version_at=root.version,
            )
            purge_facts_for_memory(session, source_id)
            sync_fts(session, source_id, None)
            vector_ids.add(source_id)
            session.delete(root)
            deleted.append(source_id)
        elif kind == "document":
            session.delete(root)
        else:
            root.status, root.content, root.content_hash = "deleted", "", None
            session.add(root)
            for job in session.exec(
                select(ConversationJob).where(ConversationJob.message_id == source_id)
            ):
                job.status, job.token, job.lease_until, job.reason_code = (
                    "cancelled",
                    None,
                    None,
                    None,
                )
                session.add(job)
        for artifact in preview["artifacts"]:
            row = session.get(_ARTIFACT_KINDS[artifact["kind"]], artifact["id"])
            if artifact["kind"] == "proposal":
                invalidate_deleted_source_proposal(
                    session, row, source_id=source_id, actor=principal.user_id or ""
                )
            else:
                session.delete(row)
        removed = set(deleted) | {source_id}
        session.exec(delete(MemoryCheckpoint).where(MemoryCheckpoint.memory_id.in_(removed)))
        session.exec(
            delete(MemoryEdge).where(
                or_(
                    MemoryEdge.source_memory_id.in_(removed),
                    MemoryEdge.target_memory_id.in_(removed),
                )
            )
        )
        session.commit()
    failures = [ident for ident in sorted(vector_ids) if not sync_vector_delete(ident)]
    return {
        "ok": True,
        "source_kind": kind,
        "source_id": source_id,
        "deleted": sorted(deleted),
        "retracted": sorted(retracted),
        "preserved": sorted(preserved),
        "review_required": [
            row["id"] for row in preview["affected"] if row["disposition"] == "review_required"
        ],
        "vector_cleanup_pending": failures,
        "warnings": ["vector cleanup incomplete; SQL status remains authoritative"]
        if failures
        else [],
    }
