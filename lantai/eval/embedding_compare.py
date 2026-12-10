"""Compare two generators on synthetic data in new physical collections only."""

from __future__ import annotations

import json
from argparse import ArgumentParser
from functools import partial
from pathlib import Path
from unittest.mock import patch

from lantai.eval.deterministic_embed import embed_for_eval
from lantai.eval.intervals import wilson


def run_embedding_comparison(
    root: Path,
    *,
    baseline_embed=embed_for_eval,
    candidate_embed=None,
    baseline_model: str = "synthetic-hash-a",
    candidate_model: str = "synthetic-hash-b",
    k: int = 10,
) -> dict:
    """Measure clean and deliberately mixed spaces; never accept personal fixtures.

    Exact-text synthetic probes isolate the generator mismatch from reasoning or
    retrieval difficulty. Callbacks are the external embedding boundary; the CLI
    uses deterministic local generators and cannot open an existing collection.
    """
    if type(k) is not int or k < 1:
        raise ValueError("k must be positive")
    if not baseline_model or not candidate_model or baseline_model == candidate_model:
        raise ValueError("two distinct synthetic model identities are required")
    root = Path(root).resolve()
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise ValueError("comparison requires a new empty directory")
    root.mkdir(parents=True, exist_ok=True)
    if candidate_embed is None:
        candidate_embed = partial(embed_for_eval, seed="synthetic-b")

    from sqlmodel import select

    from lantai.core.settings import settings
    from lantai.eval.deterministic_env import staged_deterministic_env
    from lantai.models.tables import MemoryItem
    from lantai.storage import db
    from lantai.storage.vector_store import ChromaVectorStore

    # Distinct canaries make exact self-retrieval a known-answer diagnostic.
    texts = [
        f"合成档案 {index:02d} 的校验标记 {index * 7919:06d}，维护批次 {index * 1031:05d}。"
        for index in range(1, 31)
    ]
    ids = [f"synthetic-{index:02d}" for index in range(1, 31)]
    observations: dict[str, list[dict]] = {}
    metrics: dict[str, dict] = {}
    with staged_deterministic_env(root):
        with db.get_session() as session:
            session.add_all(
                MemoryItem(id=ident, content=text, user_id="synthetic-comparison")
                for ident, text in zip(ids, texts, strict=True)
            )
            session.commit()
            documents = session.exec(select(MemoryItem).order_by(MemoryItem.id)).all()
            texts = [item.content for item in documents]
            ids = [item.id for item in documents]
        baseline_store = None
        for arm, model, embedder in (
            ("baseline", baseline_model, baseline_embed),
            ("candidate", candidate_model, candidate_embed),
        ):
            with (
                patch.object(settings, "CHROMADB_PATH", str(root / arm)),
                patch.object(settings, "EMBED_MODEL", model),
            ):
                store = ChromaVectorStore()
                vectors = embedder(texts)
                store.add(ids, vectors, [{"user_id": "synthetic-comparison"}] * len(ids))
                rows = []
                for ident, vector in zip(ids, vectors, strict=True):
                    hits = store.search(vector, k)
                    rows.append({"case_id": ident, "hit": ident in {hit["id"] for hit in hits}})
                observations[arm] = rows
                successes = sum(row["hit"] for row in rows)
                metrics[arm] = {
                    "model": model,
                    "identity": store.identity_status()["stored"],
                    "successes": successes,
                    "total": len(rows),
                    "recall_at_k": successes / len(rows),
                    "recall_at_k_ci": wilson(successes, len(rows)),
                }
                if arm == "baseline":
                    baseline_store = store
                    continue
                refused = False
                try:
                    baseline_store.search(vectors[0], k)
                except ValueError as exc:
                    if "identity mismatch" not in str(exc):
                        raise
                    refused = True
                # Evaluation-only counterfactual: bypass the guard to measure
                # what mixed generators would do. Never used by a service path.
                mixed = baseline_store._collection.query(
                    query_embeddings=vectors, n_results=k, include=["distances"]
                )
                mixed_rows = [
                    {"case_id": ident, "hit": ident in hits}
                    for ident, hits in zip(ids, mixed["ids"], strict=True)
                ]
                observations["unguarded_mixed"] = mixed_rows
                successes = sum(row["hit"] for row in mixed_rows)
                metrics["unguarded_mixed"] = {
                    "successes": successes,
                    "total": len(mixed_rows),
                    "recall_at_k": successes / len(mixed_rows),
                    "recall_at_k_ci": wilson(successes, len(mixed_rows)),
                }
    differences = [
        {
            "case_id": old["case_id"],
            "baseline_hit": old["hit"],
            "candidate_hit": new["hit"],
            "delta": int(new["hit"]) - int(old["hit"]),
        }
        for old, new in zip(observations["baseline"], observations["candidate"], strict=True)
    ]
    return {
        "fixture_version": "synthetic-generator-canaries-30-v1",
        "case_count": len(ids),
        "k": k,
        **metrics,
        "mismatched_generator_refused": refused,
        "worst_queries": sorted(differences, key=lambda row: (row["delta"], row["case_id"]))[:10],
        "observations": observations,
        "limits": "Exact-text synthetic probes; no production model-quality, migration or cutover claim.",
    }


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--top-k", type=int, default=10)
    args = parser.parse_args()
    if args.top_k < 1:
        parser.error("--top-k must be positive")
    report = run_embedding_comparison(args.data_dir, k=args.top_k)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
