"""Exact, idempotent cleanup of Hermes session sources, never formal memories."""

import json
import logging

from sqlmodel import delete, select

from lantai.core.settings import settings
from lantai.core.text import valid_purge_session_id
from lantai.core.time import utcnow
from lantai.models.tables import (
    DocumentChunk,
    MemoryCandidate,
    MemoryEdge,
    MemoryItem,
    MemoryProposal,
    RawDocument,
    RetrievalEvent,
    SessionCheckpoint,
)
from lantai.storage import db

logger = logging.getLogger(__name__)


def purge_session(session_id: str) -> dict:
    """Remove exact-session transient sources in one database transaction."""
    if not valid_purge_session_id(session_id):
        raise ValueError("Invalid purge session identifier")
    with db.get_session() as session:
        session.exec(delete(SessionCheckpoint).where(SessionCheckpoint.session_id == session_id))
        events = session.exec(
            select(RetrievalEvent).where(RetrievalEvent.session_id == session_id)
        ).all()
        for event in events:
            event.query_text = ""
            event.query_norm_hash = ""
            event.used_ids = []
            event.receipt_status = "vetoed"
            event.receipt_at = event.receipt_at or utcnow()
            session.add(event)
        all_candidates = session.exec(
            select(MemoryCandidate).where(
                MemoryCandidate.session_id == session_id,
            )
        ).all()
        document_ids = {candidate.document_id for candidate in all_candidates}
        document_ids.update(
            session.exec(select(RawDocument.id).where(RawDocument.session_id == session_id)).all()
        )
        candidate_ids = {candidate.id for candidate in all_candidates}
        source_ids = document_ids | candidate_ids
        linked_memories = (
            set(
                session.exec(
                    select(MemoryEdge.target_memory_id).where(
                        MemoryEdge.source_memory_id.in_(source_ids)
                    )
                ).all()
            )
            if source_ids
            else set()
        )
        memories = session.exec(select(MemoryItem)).all()
        for memory in memories:
            if (
                memory.session_id == session_id
                or (memory.provenance or {}).get("origin_session_id") == session_id
                or source_ids.intersection(memory.source_ids or [])
                or memory.id in linked_memories
            ):
                provenance = dict(memory.provenance or {})
                deleted = list(provenance.get("deleted_source_sessions") or [])
                if session_id not in deleted:
                    provenance["deleted_source_sessions"] = [*deleted, session_id]
                    memory.provenance = provenance
                    session.add(memory)
        # A queued proposal must not promote the removed candidate afterwards.
        for proposal in session.exec(
            select(MemoryProposal).where(MemoryProposal.status.in_(["pending", "approved"]))
        ).all():
            if proposal.session_id == session_id or proposal.candidate_id in candidate_ids:
                proposal.status = "rejected"
                proposal.proposed_patch = {}
                proposal.reason = "来源会话已删除"
                proposal.decision_reason = "来源会话已删除"
                proposal.decided_at = utcnow()
                session.add(proposal)
        # Ingestion status is not promotion evidence (fastpath/gated can still
        # await a decision). Retain only candidates with actual formal use.
        retained_candidates = {
            source_id for memory in memories for source_id in (memory.source_ids or [])
        }
        if candidate_ids:
            retained_candidates.update(
                session.exec(
                    select(MemoryEdge.source_memory_id).where(
                        MemoryEdge.source_memory_id.in_(candidate_ids)
                    )
                ).all()
            )
            retained_candidates.update(
                session.exec(
                    select(MemoryProposal.candidate_id).where(
                        MemoryProposal.candidate_id.in_(candidate_ids),
                        MemoryProposal.status == "applied",
                    )
                ).all()
            )
        candidates = [c for c in all_candidates if c.id not in retained_candidates]
        for candidate in candidates:
            session.delete(candidate)
        session.flush()
        for document_id in document_ids:
            # Dialogue deduplicates raw documents globally: another candidate or
            # a promoted memory may still depend on this same original document.
            if session.exec(
                select(MemoryCandidate.id).where(MemoryCandidate.document_id == document_id)
            ).first():
                continue
            if any(document_id in (memory.source_ids or []) for memory in memories):
                continue
            if session.exec(
                select(MemoryEdge.id).where(MemoryEdge.source_memory_id == document_id)
            ).first():
                continue
            document = session.get(RawDocument, document_id)
            if document is None or document.session_id not in (None, "", session_id):
                continue
            session.exec(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
            session.delete(document)
        session.commit()
    return {"ok": True, "session_id": session_id}


def replay_pending_session_purges() -> int:
    """Replay content-free durable requests; remove each only after committed cleanup."""
    queue = settings.data_home / "pending-session-purges"
    completed = 0
    for path in queue.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or set(payload) != {"session_id"}:
                continue
            purge_session(payload["session_id"])
            path.unlink(missing_ok=True)
            completed += 1
        except Exception:
            logger.warning("Session cleanup remains pending", exc_info=True)
    return completed
