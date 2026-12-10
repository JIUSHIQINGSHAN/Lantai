"""Synthetic writer/deleter scenarios with complete SQLite marker discovery.

The report covers live database copies, FTS and Chroma identifiers. It makes no
claim about backups, previous host contexts, or external model forgetting.
"""

from __future__ import annotations

import hashlib
import json
from argparse import ArgumentParser
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from lantai.eval.delete_residue import scan_residue


@contextmanager
def _case_environment(root: Path):
    from sqlmodel import SQLModel, create_engine

    from lantai.core.settings import settings
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.eval.deterministic_env import staged_deterministic_env
    from lantai.storage import db, vector_store
    from lantai.storage.fts import init_fts

    with ExitStack() as stack:
        stack.enter_context(staged_deterministic_env(root, data_dir=root))
        db.engine.dispose()
        engine = create_engine(settings.DATABASE_URL, connect_args={"check_same_thread": False})
        stack.callback(engine.dispose)
        # SQLite DDL otherwise commits each table separately on a new disk store.
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            SQLModel.metadata.create_all(connection)
        with engine.connect() as connection:
            if not init_fts(connection.connection.driver_connection):
                raise RuntimeError("the residue cases require real SQLite FTS")
        stack.enter_context(patch.object(db, "engine", engine))
        for module in ("lantai.services.memory_service", "lantai.services.record_ops_service"):
            stack.enter_context(patch(f"{module}.embed", embed_for_eval))
        stack.enter_context(patch.object(settings, "DIALOGUE_ENABLED", True))
        try:
            yield db.engine
        finally:
            try:
                store = vector_store._store
                if store is not None:
                    store._client.close()
            finally:
                db.engine.dispose()


def _raw_memory(marker: str, principal, session_id: str) -> str:
    from lantai.models.schemas import RawMemoryReq
    from lantai.services.memory_service import add_raw_memory

    receipt = add_raw_memory(
        RawMemoryReq(content=f"Synthetic archive marker {marker}.", session_id=session_id),
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        agent_id=principal.agent_id,
        principal=principal,
    )
    if not receipt.get("memory_id") or receipt.get("warnings"):
        raise RuntimeError("synthetic raw writer failed")
    return receipt["memory_id"]


def _apply_candidate(candidate_id: str, principal) -> str:
    from lantai.evolution.promoter import apply_proposal
    from lantai.models.tables import MemoryCandidate, MemoryProposal
    from lantai.storage import db

    proposal_id = f"synthetic-proposal-{candidate_id}"
    with db.get_session() as session:
        candidate = session.get(MemoryCandidate, candidate_id)
        if candidate is None:
            raise RuntimeError("synthetic candidate was not persisted")
        session.add(
            MemoryProposal(
                id=proposal_id,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                agent_id=principal.agent_id,
                session_id=candidate.session_id,
                candidate_id=candidate_id,
                proposal_type="add",
                evidence_ids=[candidate_id],
                status="approved",
                confidence=0.95,
                proposed_patch={"content": candidate.summary, "memory_type": "semantic"},
                provenance=dict(candidate.provenance),
            )
        )
        session.commit()
    receipt = apply_proposal(proposal_id, principal=principal)
    if not receipt.get("ok") or not receipt.get("memory_id") or receipt.get("warnings"):
        raise RuntimeError("synthetic proposal writer failed")
    return receipt["memory_id"]


def _proposal_fixture(marker: str, principal) -> str:
    from lantai.models.tables import MemoryCandidate, RawDocument
    from lantai.storage import db

    content = f"Synthetic proposal archive marker {marker}."
    with db.get_session() as session:
        session.add(
            RawDocument(
                id="synthetic-document",
                source_type="synthetic-evaluation",
                source_id="fixture",
                url="",
                title="Synthetic document",
                content_hash=hashlib.sha256(content.encode()).hexdigest(),
                content=content,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                agent_id=principal.agent_id,
            )
        )
        session.add(
            MemoryCandidate(
                id="synthetic-candidate",
                document_id="synthetic-document",
                summary=content,
                claims=[content],
                status="pending_review",
                extractor_confidence=0.95,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                agent_id=principal.agent_id,
            )
        )
        session.commit()
    return _apply_candidate("synthetic-candidate", principal)


def _dialogue_candidate(marker: str, principal, session_id: str) -> str:
    from lantai.ingestion.dialogue import ingest_dialogue

    receipt = ingest_dialogue(
        f"记住：合成档案的校验标记是 {marker}。",
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        agent_id=principal.agent_id,
        session_id=session_id,
    )
    if not receipt.get("candidate_id"):
        raise RuntimeError("synthetic dialogue writer failed")
    return receipt["candidate_id"]


def _confirm(kind: str, ident: str, principal, engine) -> dict:
    from lantai.services.deletion_service import apply_deletion, preview_deletion

    preview = preview_deletion(kind, ident, principal=principal, engine=engine)
    receipt = apply_deletion(
        kind,
        ident,
        principal=principal,
        engine=engine,
        action="delete",
        confirm=True,
        preview_token=preview["preview_token"],
    )
    if not receipt.get("ok") or receipt.get("warnings"):
        raise RuntimeError("synthetic confirmed deletion failed")
    return receipt


def _observe_case(root: Path, case_id: str) -> dict:
    from lantai.core.acl import Principal
    from lantai.models.tables import MemoryCandidate
    from lantai.storage import db, vector_store

    marker = f"SYNTHETIC-RESIDUE-{case_id.upper()}-734921"
    principal = Principal(user_id="synthetic-residue-owner", tenant_id="synthetic-tenant")
    session_id = f"synthetic-residue-{case_id}"
    extra = {}
    allowed_retention = set()
    with _case_environment(root) as engine:
        if case_id == "proposal_internal":
            memory_id = _proposal_fixture(marker, principal)
            source, entry = "approved_proposal", "promoter.delete_memory"
            allowed_retention = {
                ("rawdocument", "content"),
                ("memorycandidate", "summary"),
                ("memorycandidate", "claims"),
            }
        elif case_id == "message_confirmed":
            from lantai.services.conversation_consumer import process_next_conversation_job
            from lantai.services.conversation_service import MessageStore

            capture = MessageStore(engine).capture(
                principal,
                {
                    "host_id": "synthetic-host",
                    "conversation_id": session_id,
                    "source_message_id": "synthetic-message",
                    "role": "user",
                    "content": f"记住：合成档案的校验标记是 {marker}。",
                },
            )
            job = process_next_conversation_job(engine=engine)
            if not job or job["status"] != "completed":
                raise RuntimeError("synthetic conversation consumer failed")
            memory_id = _apply_candidate(job["candidate_id"], principal)
            source, entry = "conversation_capture_and_consumer", "confirmed_message_deletion"
        elif case_id == "document_confirmed":
            candidate_id = _dialogue_candidate(marker, principal, session_id)
            memory_id = _apply_candidate(candidate_id, principal)
            with db.get_session() as session:
                document_id = session.get(MemoryCandidate, candidate_id).document_id
            source, entry = "dialogue_ingestion", "confirmed_document_deletion"
        else:
            memory_id = _raw_memory(marker, principal, session_id)
            source, entry = "raw_user_write", "legacy_http_then_confirmed_memory_deletion"
            if case_id == "session_purge":
                from lantai.services.checkpoint_service import write_session_checkpoint

                transient = "SYNTHETIC-TRANSIENT-SESSION-482731"
                _dialogue_candidate(transient, principal, session_id)
                receipt = write_session_checkpoint(
                    session_id, {"cp_active_intent": transient}, principal=principal
                )
                if receipt.get("blocks_written") != 1:
                    raise RuntimeError("synthetic checkpoint writer failed")
                extra["transient_before"] = scan_residue(engine, [transient])
                entry = "purge_session_preserves_formal_memory"
                allowed_retention = {
                    ("memoryitem", "content"),
                    ("evidence", "content"),
                    ("memory_fts", "content"),
                    ("memory_fts_content", "c1"),
                }

        before = scan_residue(engine, [marker])
        store = vector_store.get_vector_store()
        vector_before = store.has(memory_id)
        if case_id == "user_http_confirmed":
            from fastapi import FastAPI
            from fastapi.testclient import TestClient

            from lantai.api.routes_terminal import router
            from lantai.core.auth import get_current_user

            app = FastAPI()
            app.include_router(router)
            app.dependency_overrides[get_current_user] = lambda: principal
            with TestClient(app) as client:
                response = client.delete(f"/terminal/memory/{memory_id}")
            extra["legacy_http_status"] = response.status_code
            if response.status_code != 409:
                raise RuntimeError("legacy HTTP deletion did not require copy review")
            _confirm("memory", memory_id, principal, engine)
        elif case_id == "proposal_internal":
            from lantai.evolution.promoter import delete_memory

            receipt = delete_memory(memory_id, principal=principal)
            if not receipt.get("ok") or receipt.get("warnings"):
                raise RuntimeError("internal proposal-memory deletion failed")
        elif case_id == "message_confirmed":
            _confirm("message", capture["message_id"], principal, engine)
        elif case_id == "document_confirmed":
            _confirm("document", document_id, principal, engine)
        else:
            from lantai.services.session_lifecycle_service import purge_session

            if not purge_session(session_id).get("ok"):
                raise RuntimeError("synthetic session purge failed")
            extra["transient_after"] = scan_residue(engine, [transient])

        after = scan_residue(engine, [marker])
        retained, unexpected = [], []
        for hit in after:
            expected = (hit["table"], hit["column"]) in allowed_retention and hit["count"] == 1
            (retained if expected else unexpected).append(hit)
        vector_after = store.has(memory_id)
        expected_vector = case_id == "session_purge"
        passed = bool(before) and vector_before and vector_after == expected_vector
        passed = passed and not unexpected and not extra.get("transient_after")
        passed = passed and {(hit["table"], hit["column"]) for hit in retained} == allowed_retention
        return {
            "id": case_id,
            "source": source,
            "entry": entry,
            "marker": marker,
            "before": before,
            "after": after,
            "retained": retained,
            "retention_reason": "independent source originals remain"
            if case_id == "proposal_internal"
            else "session purge retains formal knowledge and its index/evidence"
            if case_id == "session_purge"
            else None,
            "unexpected": unexpected,
            "vector": {
                "before": vector_before,
                "after": vector_after,
                "expected_after": expected_vector,
            },
            "passed": bool(passed),
            **extra,
        }


def run_delete_residue_cases(root: Path) -> dict:
    """Exercise actual writes/deletes in five fresh synthetic databases only."""
    root = Path(root).resolve()
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise ValueError("residue evaluation requires a new empty data directory")
    root.mkdir(parents=True, exist_ok=True)
    cases = [
        _observe_case(root / case_id, case_id)
        for case_id in (
            "user_http_confirmed",
            "proposal_internal",
            "message_confirmed",
            "document_confirmed",
            "session_purge",
        )
    ]
    return {
        "fixture_version": "synthetic-delete-residue-cases-v1",
        "storage": "real SQLite/FTS and Chroma; deterministic external embeddings",
        "cases": cases,
        "passed": all(case["passed"] for case in cases),
        "limits": "Synthetic live-store copies only; no personal data, backups, host-context or external-model claim.",
    }


def main() -> int:
    """Write a synthetic residue report; fail when an unexpected copy survives."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.data_dir.resolve()):
        parser.error("output must be outside the synthetic storage directory")
    report = run_delete_residue_cases(args.data_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
