"""Offline four-arm evaluation of synthetic implicit constraint delivery."""

import json
from argparse import ArgumentParser
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from unittest.mock import patch

from lantai.eval.implicit_assoc_cases import CASES, validate_cases
from lantai.eval.intervals import wilson


def run_implicit_eval(root: Path, *, limit: int | None = None) -> dict:
    """Measure stored/delivered independently; usage remains unknown without a reader."""
    root = Path(root).resolve()
    if root.exists() and any(root.iterdir()):
        raise ValueError("evaluation requires an empty directory")
    root.mkdir(parents=True, exist_ok=True)
    cases = CASES[:limit]
    if not cases or validate_cases(cases):
        raise ValueError("invalid implicit fixtures")
    observations, arms = [], {}
    # Chroma retains clients for each physical path until process exit. Recycle
    # one worker per case so a full report cannot retain 120 systems at once.
    with ProcessPoolExecutor(max_workers=1, max_tasks_per_child=1) as executor:
        for rows in executor.map(_run_case, [root] * len(cases), cases):
            observations.extend(rows)
    for resident in (False, True):
        for graph in (False, True):
            arm = f"resident_{'on' if resident else 'off'}_graph_{'on' if graph else 'off'}"
            rows = [row for row in observations if row["arm"] == arm]
            arms[arm] = {
                key: dict(
                    successes=sum(row[key] for row in rows),
                    total=len(rows),
                    ci95=wilson(sum(row[key] for row in rows), len(rows)),
                )
                for key in ("stored", "delivered")
            }
            arms[arm]["used"] = None
    return dict(
        fixture_version="implicit-constraints-30-v1",
        arms=arms,
        observations=observations,
        limits="Synthetic offline delivery only; no answer model or production quality claim.",
    )


def _run_case(root: Path, case: dict) -> list[dict]:
    from sqlmodel import select

    from lantai.cognition.context import load_core_profile, render_core_slot
    from lantai.cognition.shishi import ShishiEngine
    from lantai.core.acl import Principal
    from lantai.core.settings import settings
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.eval.deterministic_env import staged_deterministic_env
    from lantai.models.tables import MemoryItem
    from lantai.retrieval.graph_retriever import graph_augmented_search
    from lantai.retrieval.hybrid import hybrid_search
    from lantai.storage import db
    from lantai.storage.fts import sync_fts
    from lantai.storage.vector_store import get_vector_store

    observations = []
    for resident in (False, True):
        for graph in (False, True):
            arm = f"resident_{'on' if resident else 'off'}_graph_{'on' if graph else 'off'}"
            directory = root / arm / case["id"]
            directory.mkdir(parents=True)
            principal = Principal(user_id="synthetic-implicit")
            with (
                staged_deterministic_env(directory),
                patch.object(settings, "CORE_PROFILE_INJECTION_ENABLED", resident),
                patch.object(settings, "RERANKER_ENABLED", False),
            ):
                with db.get_session() as session:
                    memory = MemoryItem(
                        id=case["id"],
                        key=case["id"],
                        content=case["memory"],
                        user_id=principal.user_id,
                        status="active",
                        namespace="synthetic",
                        memory_type="semantic",
                        lane="general",
                    )
                    session.add(memory)
                    sync_fts(session, memory.id, memory.content)
                    session.commit()
                    get_vector_store().add(
                        [memory.id],
                        embed_for_eval([memory.content]),
                        [
                            {
                                "user_id": principal.user_id,
                                "lane": "general",
                                "namespace": "synthetic",
                            }
                        ],
                    )
                    ShishiEngine(session, principal=principal).seal_core_memory(
                        "policy", case["memory"], namespace="synthetic"
                    )
                    stored = (
                        session.exec(select(MemoryItem).where(MemoryItem.id == memory.id)).first()
                        is not None
                    )
                    selected, receipt = load_core_profile(
                        session, principal=principal, namespace="synthetic"
                    )
                    core_frame = render_core_slot(selected)
                if graph:
                    result = graph_augmented_search(
                        case["query"], principal=principal, namespace="synthetic"
                    )
                    recalled = [row["memory"]["content"] for row in result["primary_results"]]
                    recalled += [row.get("content", "") for row in result["associated_memories"]]
                else:
                    result = hybrid_search(
                        case["query"],
                        principal=principal,
                        namespace="synthetic",
                        use_rerank=False,
                    )
                    recalled = [row["memory"]["content"] for row in result]
                frame = core_frame + "\n" + "\n".join(recalled)
                observations.append(
                    dict(
                        arm=arm,
                        case_id=case["id"],
                        stored=stored,
                        delivered=case["memory"] in frame,
                        used=None,
                        core_profile_receipt=receipt,
                    )
                )
    return observations


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = run_implicit_eval(args.data_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
