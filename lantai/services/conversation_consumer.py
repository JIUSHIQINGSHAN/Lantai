"""Execute durable conversation jobs with lease-guarded SQLite commits."""

import logging
from datetime import datetime

from sqlalchemy import Engine
from sqlmodel import Session

from lantai.core.auth import Principal
from lantai.core.ids import new_id
from lantai.core.time import parse_iso_utc
from lantai.models.tables import IngestEvent
from lantai.services.conversation_service import ConversationPrincipal, MessageStore
from lantai.storage import db

logger = logging.getLogger("lantai.conversation")


def process_next_conversation_job(
    principal: ConversationPrincipal | None = None,
    *,
    engine: Engine | None = None,
    lease_seconds: int = 60,
    now: datetime | None = None,
) -> dict | None:
    """Claim, extract outside the write lock, then atomically persist one job."""
    database_engine = engine or db.engine
    store = MessageStore(database_engine)
    claim = (
        store.claim_next_with_lease(lease_seconds=lease_seconds, now=now)
        if principal is None
        else store.claim_with_lease(principal, lease_seconds=lease_seconds, now=now)
    )
    if claim is None:
        return None

    scoped_principal = principal or Principal(
        user_id=claim["user_id"],
        tenant_id=claim["tenant_id"] or None,
        agent_id=claim["agent_id"] or None,
    )
    source = store.load_current_claim(scoped_principal, claim["job_id"], claim["token"], now=now)
    if source is None:
        return {"job_id": claim["job_id"], "status": "lease_lost"}

    from lantai.security.injection_guard import check_prompt_injection

    injection_suspected, _ = check_prompt_injection(source["content"])
    if injection_suspected:
        held = store.finish(
            scoped_principal,
            claim["job_id"],
            claim["token"],
            outcome="held",
            now=now,
        )
        return {
            "job_id": claim["job_id"],
            "message_id": source["message_id"],
            "status": "held" if held else "lease_lost",
        }

    try:
        from lantai.ingestion.dialogue import persist_prepared_dialogue, prepare_dialogue
        from lantai.llm.prompts import DIALOGUE_EXTRACT_SYS, DIALOGUE_EXTRACT_USER_TEMPLATE
        from lantai.services.prompt_service import get_prompt

        with Session(database_engine) as prompt_session:
            prompt_overrides = {
                "EXTRACT_SYS": get_prompt(
                    "EXTRACT_SYS", DIALOGUE_EXTRACT_SYS, session=prompt_session
                ),
                "EXTRACT_USER_TEMPLATE": get_prompt(
                    "EXTRACT_USER_TEMPLATE", DIALOGUE_EXTRACT_USER_TEMPLATE, session=prompt_session
                ),
            }

        prepared = prepare_dialogue(
            source["content"],
            source="conversation",
            created_at=(
                parse_iso_utc(source["occurred_at"]) if source["occurred_at"] is not None else None
            ),
            session_id=source["conversation_id"],
            prompt_overrides=prompt_overrides,
        )

        def persist(session):
            event = IngestEvent(
                id=new_id("ing"),
                channel="dialogue",
                user_id=scoped_principal.user_id,
                tenant_id=scoped_principal.tenant_id or None,
                agent_id=scoped_principal.agent_id or None,
                session_id=source["conversation_id"],
                outcome="processing",
            )
            session.add(event)
            session.flush()
            provenance = {
                "conversation_message_id": source["message_id"],
                "conversation_job_id": claim["job_id"],
                "source_ids": [source["message_id"]],
                "source_message_id": source["source_message_id"],
                "host_id": source["host_id"],
                "conversation_id": source["conversation_id"],
                "workspace_id": source["workspace_id"],
                "role": source["role"],
                "completion": source["completion"],
                "occurred_at": source["occurred_at"],
                "received_at": source["received_at"],
            }
            return persist_prepared_dialogue(
                session,
                prepared,
                user_id=scoped_principal.user_id,
                source=f"conversation:{source['message_id']}",
                session_id=source["conversation_id"],
                tenant_id=scoped_principal.tenant_id or None,
                agent_id=scoped_principal.agent_id or None,
                ingest_event_ids=[event.id],
                provenance_extra=provenance,
            )

        committed, result = store.complete_with_commit(
            scoped_principal,
            claim["job_id"],
            claim["token"],
            persist_fn=persist,
            now=now,
        )
    except Exception as exc:
        logger.warning(
            "conversation job %s processing failed: %s", claim["job_id"], type(exc).__name__
        )
        retried = store.finish(
            scoped_principal,
            claim["job_id"],
            claim["token"],
            outcome="retry",
            now=now,
        )
        return {
            "job_id": claim["job_id"],
            "message_id": source["message_id"],
            "status": "retry" if retried else "lease_lost",
        }

    if committed:
        return {
            "job_id": claim["job_id"],
            "message_id": source["message_id"],
            **result,
            "candidate_status": result.get("status"),
            "status": "completed",
        }
    current = store.get(scoped_principal, source["message_id"])
    status = "cancelled" if current and current["status"] == "deleted" else "lease_lost"
    return {"job_id": claim["job_id"], "message_id": source["message_id"], "status": status}


def drain_conversation_jobs(
    *, engine: Engine | None = None, max_jobs: int = 100, lease_seconds: int = 60
) -> list[dict]:
    """Process due jobs until the queue is empty or the per-run bound is reached."""
    if type(max_jobs) is not int or not 1 <= max_jobs <= 1000:
        raise ValueError("Conversation drain limit must be between 1 and 1000")
    results = []
    for _ in range(max_jobs):
        result = process_next_conversation_job(engine=engine, lease_seconds=lease_seconds)
        if result is None:
            break
        results.append(result)
    return results
