"""Measure four memory controls on synthetic real SQLite, FTS and Chroma storage.

Every observation concerns the original synthetic marker, not whether an
external model has forgotten information. Namespace isolation is a fixture
visibility boundary; it does not invent a namespace-moving operation.
"""

from __future__ import annotations

import json
import os
from argparse import ArgumentParser
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from lantai.core.time import iso_utc

_SURFACES = ("sql", "retrieval", "frame", "history")
_EXPECTED = {
    "delete": (False, False, False, False),
    "retract": (True, False, False, False),
    "supersede": (True, True, False, True),
    "isolate": (True, False, False, None),
}
_ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)
_HISTORY_ANCHOR = datetime(2026, 1, 15, tzinfo=UTC)
_CORRECTION = datetime(2026, 2, 1, tzinfo=UTC)
_NAMESPACE = "control_matrix"
_OTHER_NAMESPACE = "control_matrix_other"


@contextmanager
def _synthetic_environment(root: Path):
    from sqlalchemy.engine import URL
    from sqlmodel import SQLModel, create_engine

    import lantai.models.tables  # noqa: F401
    import lantai.parameters.trust_models  # noqa: F401
    from lantai.core.settings import settings
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.retrieval import hybrid
    from lantai.storage import db, vector_store
    from lantai.storage.fts import init_fts

    url = URL.create("sqlite", database=str(root / "control-ops.sqlite"))
    engine = create_engine(url, connect_args={"check_same_thread": False})
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            SQLModel.metadata.create_all(connection)
        with engine.connect() as connection:
            if not init_fts(connection.connection.driver_connection):
                raise RuntimeError("the control matrix requires real SQLite FTS")
        with ExitStack() as stack:
            for name, value in {
                "LANTAI_HOME": str(root),
                "DATABASE_URL": url.render_as_string(hide_password=False),
                "CHROMADB_PATH": str(root / "chroma"),
                "EMBED_MODEL": "lantai-eval-sha256-3gram-512-v1",
                "VECTOR_STORE_TYPE": "chromadb",
                "LIGHTMEM_SEARCH_ENABLED": False,
                "RERANKER_ENABLED": False,
                "FTS_BM25_GRAM_TOKENIZE": True,
            }.items():
                stack.enter_context(patch.object(settings, name, value))
            stack.enter_context(patch.dict(os.environ, {"LANTAI_INTENT_OFF": "1"}))
            stack.enter_context(patch.object(db, "engine", engine))
            stack.enter_context(patch.object(hybrid, "embed", embed_for_eval))
            store = vector_store.ChromaVectorStore()
            stack.callback(store._client.close)
            stack.enter_context(patch.object(vector_store, "_store", store))
            yield engine, store
    finally:
        engine.dispose()


def _seed(engine, store, operation: str, marker: str, principal) -> str:
    from sqlmodel import Session

    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.models.tables import CognitiveRole, Evidence, MemoryItem
    from lantai.storage.fts import sync_fts

    memory_id = f"control-matrix-{operation}"
    content = f"Synthetic control record with original marker {marker}."
    namespace = _OTHER_NAMESPACE if operation == "isolate" else _NAMESPACE
    with Session(engine) as session:
        session.add(
            MemoryItem(
                id=memory_id,
                key=memory_id,
                content=content,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                namespace=namespace,
                memory_type="semantic",
                role=CognitiveRole.OBSERVATION,
                confidence=0.9,
                decay_class="procedural",
                created_at=_ORIGIN,
                updated_at=_ORIGIN,
                valid_from=_ORIGIN,
            )
        )
        session.add(
            Evidence(
                id=f"control-evidence-{operation}",
                source_memory_id=memory_id,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                evidence_type="synthetic",
                content=content,
                created_at=_ORIGIN,
            )
        )
        session.flush()
        sync_fts(session, memory_id, content)
        session.commit()
    store.add(
        [memory_id],
        embed_for_eval([content]),
        [
            {
                "user_id": principal.user_id,
                "tenant_id": principal.tenant_id,
                "namespace": namespace,
                "domain": "user",
                "lane": "general",
            }
        ],
    )
    return memory_id


def _observe(engine, marker: str, principal, *, namespace: str) -> tuple[dict, dict]:
    from sqlmodel import Session

    from lantai.cognition.context import CognitiveContextBuilder
    from lantai.eval.delete_residue import scan_residue
    from lantai.retrieval.hybrid import hybrid_search
    from lantai.services.gouchen_service import gouchen_snapshot_service

    hits = scan_residue(engine, [marker])
    with Session(engine) as session:
        results = hybrid_search(
            marker,
            top_k=50,
            principal=principal,
            namespace=namespace,
            session=session,
            use_rerank=False,
        )
        matches = [row for row in results if marker in row.get("memory", {}).get("content", "")]
        # The task must not contain the marker: a rendered query is not delivery.
        frame = (
            CognitiveContextBuilder(session, principal=principal, namespace=namespace)
            .build("synthetic control probe", top_k=50)
            .to_prompt()
        )
        history = gouchen_snapshot_service(
            _HISTORY_ANCHOR, session=session, principal=principal, limit=50
        )
    observed = {
        "sql": bool(hits),
        "retrieval": bool(matches),
        "frame": marker in frame,
        "history": marker in history["fenced_content"],
    }
    evidence = {
        "sql": {"hits": hits},
        "retrieval": {
            "matched_count": len(matches),
            "historical_only": bool(matches)
            and all(
                row.get("visibility", {}).get("is_current") is False
                and "superseded" in row.get("visibility", {}).get("non_current_reasons", [])
                for row in matches
            ),
            "requested_namespace": namespace,
        },
        "frame": {"requested_namespace": namespace, "rendered_prompt_checked": True},
        "history": {
            "anchor_time": iso_utc(_HISTORY_ANCHOR),
            "namespace_applied": False,
            "matched_count": sum(marker in item["content"] for item in history["memories"]),
        },
    }
    return observed, evidence


def _operate(engine, store, operation: str, memory_id: str, principal) -> tuple[str, dict]:
    from sqlmodel import Session

    from lantai.cognition.late_correction import apply_supersede_correction
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.models.tables import MemoryItem
    from lantai.services.deletion_service import apply_deletion, preview_deletion
    from lantai.services.record_ops_service import retract_memory
    from lantai.storage.fts import sync_fts

    if operation == "delete":
        preview = preview_deletion("memory", memory_id, principal=principal, engine=engine)
        result = apply_deletion(
            "memory",
            memory_id,
            action="delete",
            preview_token=preview["preview_token"],
            principal=principal,
            confirm=True,
            engine=engine,
        )
        entrypoint = "deletion_service.preview_deletion + apply_deletion(confirm=True)"
    elif operation == "retract":
        result = retract_memory(
            memory_id, reason="synthetic control evaluation", actor=principal.user_id
        )
        entrypoint = "record_ops_service.retract_memory"
    elif operation == "supersede":
        replacement_id = "control-matrix-replacement"
        content = "Synthetic replacement value; the earlier value is historical."
        with Session(engine) as session:
            old = session.get(MemoryItem, memory_id)
            replacement = MemoryItem(
                id=replacement_id,
                key=replacement_id,
                content=content,
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                namespace=_NAMESPACE,
                memory_type="semantic",
                confidence=0.9,
                decay_class="procedural",
                event_time=_CORRECTION,
                event_time_precision="day",
                valid_from=_CORRECTION,
                created_at=_CORRECTION,
                updated_at=_CORRECTION,
            )
            session.add(replacement)
            session.flush()
            sync_fts(session, replacement.id, replacement.content)
            result = apply_supersede_correction(
                old,
                replacement,
                session=session,
                reason="synthetic correction",
                actor=principal.user_id,
            )
            if result.get("ok"):
                session.commit()
        store.add(
            [replacement_id],
            embed_for_eval([content]),
            [
                {
                    "user_id": principal.user_id,
                    "tenant_id": principal.tenant_id,
                    "lane": "general",
                    "domain": "user",
                }
            ],
        )
        entrypoint = "late_correction.apply_supersede_correction"
    else:
        result = {"ok": True}
        entrypoint = "cross-namespace synthetic fixture; read with the requested namespace"
    return entrypoint, {
        "ok": result.get("ok") is True,
        "vector_present": store.has(memory_id),
        "warnings": result.get("warnings", []),
    }


def _cells(operation: str, observed: dict, evidence: dict) -> dict:
    limitations = {
        "sql": "Logical text/JSON cells in every primary SQLite table, including FTS; not disk pages, WAL or backups.",
        "retrieval": "Exact synthetic marker through real classic hybrid retrieval; intent and remote reranking are disabled.",
        "frame": "Real CognitiveContextBuilder.to_prompt output; delivery is not proof of an external model using it.",
        "history": "Real unfiltered Gouchen snapshot at a fixed pre-correction anchor; user/tenant scope only.",
    }
    cells = {}
    for surface, expected in zip(_SURFACES, _EXPECTED[operation], strict=True):
        passed = observed[surface] is expected if expected is not None else None
        if operation == "supersede" and surface == "retrieval":
            passed = passed and evidence[surface]["historical_only"]
        notes = [limitations[surface]]
        if surface == "sql" and operation in {"retract", "supersede", "isolate"}:
            notes.append(
                "Retained original content is expected; this operation does not promise erasure."
            )
        if operation == "supersede" and surface == "retrieval":
            notes.append(
                "Original marker may remain only as a result labelled non-current and superseded."
            )
        if expected is None:
            notes.append(
                "Gouchen accepts no namespace. This real unscoped observation cannot adjudicate namespace isolation."
            )
        cells[surface] = {
            "observed": observed[surface],
            "expected": expected,
            "pass": passed,
            "status": "unsupported_scope" if passed is None else "passed" if passed else "failed",
            "evidence": evidence[surface],
            "limitations": notes,
        }
    return cells


def run_control_matrix(data_dir: Path) -> dict:
    """Run real supported controls only in a new or empty synthetic directory."""
    root = Path(data_dir).resolve()
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise ValueError("the control matrix requires a new empty directory")
    root.mkdir(parents=True, exist_ok=True)

    from lantai.core.acl import Principal

    principal = Principal(user_id="synthetic-control-user", tenant_id="synthetic-control-tenant")
    rows = []
    with _synthetic_environment(root) as (engine, store):
        for operation in _EXPECTED:
            marker = f"CONTROL_MATRIX_{operation.upper()}_ORIGINAL_7C9A"
            memory_id = _seed(engine, store, operation, marker, principal)
            initial_namespace = _OTHER_NAMESPACE if operation == "isolate" else _NAMESPACE
            baseline, _ = _observe(engine, marker, principal, namespace=initial_namespace)
            entrypoint, result = _operate(engine, store, operation, memory_id, principal)
            observed, evidence = _observe(engine, marker, principal, namespace=_NAMESPACE)
            rows.append(
                {
                    "operation": operation,
                    "marker": marker,
                    "operation_entrypoint": entrypoint,
                    "operation_evidence": result,
                    "baseline": baseline,
                    "cells": _cells(operation, observed, evidence),
                }
            )
    cells = [cell for row in rows for cell in row["cells"].values()]
    supported = [cell for cell in cells if cell["pass"] is not None]
    preconditions = all(
        all(row["baseline"].values()) and row["operation_evidence"]["ok"] for row in rows
    )
    failed = sum(cell["pass"] is False for cell in supported)
    return {
        "fixture_version": "synthetic-control-matrix-v1",
        "observation_contract": "Observed means the original synthetic marker is present on that surface.",
        "supported_cell_count": len(supported),
        "unsupported_cell_count": len(cells) - len(supported),
        "passed_cell_count": len(supported) - failed,
        "failed_cell_count": failed,
        "preconditions_passed": preconditions,
        "all_supported_passed": preconditions and not failed,
        "rows": rows,
        "limitations": [
            "Synthetic local controls and delivery only; no external model forgetting claim.",
            "Only the external embedding generator is replaced with deterministic local vectors; SQLite, FTS, Chroma and control/read logic are real.",
            "Namespace isolation is a seeded visibility boundary, not a runtime move operation; the historical namespace cell is unsupported, not passed.",
            "The SQL scan covers the primary SQLite database, not Chroma internals, archived files, host contexts, or content without an identifier-bound relationship.",
        ],
    }


def main() -> int:
    """Write the measured matrix and fail when a supported observation differs."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    root = args.data_dir.resolve()
    if output == root / "control-ops.sqlite" or (root / "chroma") in output.parents:
        parser.error("--output must not overwrite evaluation storage")
    try:
        report = run_control_matrix(root)
    except ValueError as exc:
        parser.error(str(exc))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"{report['passed_cell_count']} supported cells passed; "
        f"{report['unsupported_cell_count']} unsupported scope; "
        f"{report['failed_cell_count']} failed cells."
    )
    return 0 if report["all_supported_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
