"""Identifier-bound content copies shared by the two hard-delete flows."""

from sqlmodel import Session, select

from lantai.core.time import utcnow
from lantai.models.tables import (
    ConflictEvent,
    Evidence,
    MemoryCheckpoint,
    MemoryProposal,
    MemoryUsageFeedback,
)


def memory_copy_rows(session: Session, memory_ids: set[str]) -> dict[str, list]:
    """Collect direct copies, never derivatives or text-similar records."""
    rows = {kind: [] for kind in ("evidence", "feedback", "conflict", "proposal")}
    if not memory_ids:
        return rows
    for kind, model, reference in (
        ("evidence", Evidence, Evidence.source_memory_id),
        ("feedback", MemoryUsageFeedback, MemoryUsageFeedback.memory_id),
        ("conflict", ConflictEvent, ConflictEvent.memory_id),
    ):
        rows[kind] = list(session.exec(select(model).where(reference.in_(memory_ids))).all())
    refs = memory_ids | {row.id for row in rows["evidence"]}
    proposal_ids = set(
        session.exec(
            select(MemoryCheckpoint.proposal_id).where(MemoryCheckpoint.memory_id.in_(memory_ids))
        ).all()
    )
    for proposal in session.exec(select(MemoryProposal)):
        provenance = proposal.provenance if isinstance(proposal.provenance, dict) else {}
        identifiers = set()
        for value in (proposal.evidence_ids, provenance.get("source_ids", [])):
            if isinstance(value, list):
                identifiers.update(ref for ref in value if isinstance(ref, str))
        message_id = provenance.get("conversation_message_id")
        if isinstance(message_id, str):
            identifiers.add(message_id)
        if (
            proposal.id in proposal_ids
            or proposal.target_memory_id in memory_ids
            or identifiers & refs
        ):
            rows["proposal"].append(proposal)
    return rows


def invalidate_deleted_source_proposal(
    session: Session, proposal: MemoryProposal, *, source_id: str, actor: str = ""
) -> None:
    """Retain proposal identifiers/status while removing its content copies."""
    proposal.proposed_patch, proposal.reason, proposal.provenance = {}, "", {}
    if proposal.status in {"pending", "approved"}:
        proposal.status = "rejected"
        proposal.decided_by = actor
        proposal.decided_at = utcnow()
    proposal.decision_reason = f"source_deleted:{source_id}"
    session.add(proposal)
