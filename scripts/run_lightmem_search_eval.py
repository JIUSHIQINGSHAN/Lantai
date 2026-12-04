"""Compare legacy and LightMem search on the fixed, synthetic gold set.

Provider boundaries are replaced by deterministic local doubles. The report is
an orchestration/regression measurement, not evidence of remote-model quality.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.engine import URL
from sqlmodel import Session, SQLModel, create_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lantai.core.settings import settings  # noqa: E402
from lantai.eval.lightmem_search_cases import build_lightmem_search_cases  # noqa: E402
from lantai.eval.metrics import candidate_recall_at_k, precision_at_k, recall_at_k  # noqa: E402
from lantai.models.tables import MemoryEdge, MemoryItem  # noqa: E402
from lantai.retrieval import hybrid  # noqa: E402
from lantai.retrieval.hybrid import RetrievalParams  # noqa: E402
from lantai.storage.fts import init_fts, sync_fts  # noqa: E402


def _tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for part in re.findall(r"[a-z0-9_-]+|[\u4e00-\u9fff]+", text.lower()):
        if part[0].isascii():
            tokens.append(part)
        else:
            tokens.extend(part[index : index + 2] for index in range(len(part) - 1))
    return tokens


def _local_embedding(text: str, dimensions: int = 128) -> list[float]:
    vector = [0.0] * dimensions
    for token in _tokens(text):
        slot = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=4).digest(), "big")
        vector[slot % dimensions] += 1.0
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else vector


class _LocalVectorStore:
    def __init__(self, memories: list[dict]):
        self._vectors = {memory["id"]: _local_embedding(memory["content"]) for memory in memories}

    def search(self, query_embedding, top_k, filters=None):
        ranked = []
        for memory_id, vector in self._vectors.items():
            similarity = sum(a * b for a, b in zip(query_embedding, vector, strict=True))
            ranked.append((memory_id, similarity))
        ranked.sort(key=lambda pair: pair[1], reverse=True)
        return [
            {"id": memory_id, "distance": 1.0 - similarity}
            for memory_id, similarity in ranked[:top_k]
        ]


def _percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = max(0, math.ceil(quantile * len(ordered)) - 1)
    return round(ordered[index], 2)


def _bootstrap_ci(values: list[float], iterations: int = 2000) -> list[float]:
    if not values:
        return [0.0, 0.0]
    rng = random.Random(20261202)
    means = []
    for _ in range(iterations):
        total = sum(values[rng.randrange(len(values))] for _ in range(len(values)))
        means.append(total / len(values))
    means.sort()
    return [round(means[int(0.025 * iterations)], 4), round(means[int(0.975 * iterations) - 1], 4)]


def _compare_paths(treatment: dict, baseline: dict) -> dict:
    metrics = ("candidate_recall_at_2k", "precision_at_k", "recall_at_k")
    treatment_cases = {case["case_id"]: case for case in treatment["cases"]}
    baseline_cases = {case["case_id"]: case for case in baseline["cases"]}
    per_case = []
    for case_id in baseline_cases:
        per_case.append(
            {
                "case_id": case_id,
                **{
                    metric: round(
                        treatment_cases[case_id][metric] - baseline_cases[case_id][metric], 4
                    )
                    for metric in metrics
                },
            }
        )
    summary = {}
    for metric in metrics:
        deltas = [
            treatment_cases[case_id][metric] - baseline_cases[case_id][metric]
            for case_id in baseline_cases
        ]
        summary[metric] = {
            "mean_delta": round(sum(deltas) / len(deltas), 4),
            "ci95": _bootstrap_ci(deltas),
        }
    return {"per_case": per_case, "summary": summary}


def _evaluate_path(
    *, enabled: bool, graph_enabled: bool = False, dataset: dict, engine, counters: dict
) -> dict:
    memories = dataset["memories"]
    by_content = {memory["content"]: memory["id"] for memory in memories}
    local_store = _LocalVectorStore(memories)
    records = []
    latencies = []
    max_pool_size = 0
    top_k = dataset["top_k"]

    def embed(queries, timeout=None):
        counters["embedding_batches"] += 1
        return [_local_embedding(query) for query in queries]

    def rerank(query, documents, requested_k, timeout=None):
        counters["reranker_requests"] += 1
        counters["max_reranker_documents"] = max(counters["max_reranker_documents"], len(documents))
        query_tokens = set(_tokens(query))
        ranked = sorted(
            enumerate(documents),
            key=lambda pair: len(query_tokens & set(_tokens(pair[1]))),
            reverse=True,
        )
        return [
            {"index": index, "document": document, "score": 1.0 - rank / 100}
            for rank, (index, document) in enumerate(ranked[:requested_k])
        ]

    plan_by_query = {
        "如何让记忆检索支持多种说法？": ["查询改写 多个假设查询 语义表达"],
        "检索错误码 E-042 的处理记录": [],
        "截至 2025-12-31 的检索超时配置是什么？": [],
        "当前检索链路如何限制候选数量？": ["两阶段检索 去重 候选池 2 倍 top_k 精排"],
    }

    def build_plan(query, timeout=None):
        counters["query_plan_requests"] += 1
        return {
            "intent": settings.DEFAULT_INTENT,
            "candidate_n": settings.INTENT_CANDIDATE_SIZES[settings.DEFAULT_INTENT],
            "hypotheses": [query, *plan_by_query.get(query, [])],
        }

    def legacy_intent(query, timeout=None):
        counters["legacy_intent_requests"] += 1
        return {
            "intent": settings.DEFAULT_INTENT,
            "candidate_n": settings.INTENT_CANDIDATE_SIZES[settings.DEFAULT_INTENT],
        }

    with ExitStack() as stack:
        stack.enter_context(patch.object(settings, "LIGHTMEM_SEARCH_ENABLED", enabled))
        stack.enter_context(patch.object(settings, "LIGHTMEM_GRAPH_ENABLED", graph_enabled))
        stack.enter_context(patch.object(hybrid, "embed", embed))
        stack.enter_context(patch.object(hybrid, "get_vector_store", lambda: local_store))
        stack.enter_context(patch.object(hybrid, "rerank", rerank))
        stack.enter_context(patch.object(hybrid, "build_query_plan", build_plan))
        stack.enter_context(patch.object(hybrid, "classify_intent", legacy_intent))
        stack.enter_context(patch.object(hybrid.db, "get_session", lambda: Session(engine)))

        # Warm caches (jieba, SQLite page cache, lazy imports) before timing any path.
        hybrid.hybrid_search("预热查询", top_k=1, use_rerank=False)
        for key in counters:
            counters[key] = 0

        for case in dataset["cases"]:
            candidate_ids: list[str] = []
            original_rerank = rerank

            def capture_rerank(
                query,
                documents,
                requested_k,
                timeout=None,
                candidate_ids=candidate_ids,
                original_rerank=original_rerank,
            ):
                candidate_ids.extend(
                    by_content[document] for document in documents if document in by_content
                )
                return original_rerank(query, documents, requested_k, timeout=timeout)

            with patch.object(hybrid, "rerank", capture_rerank):
                started = time.perf_counter()
                as_of = datetime.fromisoformat(case["as_of"]) if case.get("as_of") else None
                results = hybrid.hybrid_search(
                    case["query"],
                    top_k=top_k,
                    as_of=as_of,
                    use_rerank=True,
                    params=RetrievalParams.from_overrides({"RERANKER_ENABLED": True}),
                )
                elapsed_ms = (time.perf_counter() - started) * 1000
            result_ids = [result["memory"]["id"] for result in results]
            gold_ids = set(case["gold_ids"])
            max_pool_size = max(max_pool_size, len(candidate_ids))
            latencies.append(elapsed_ms)
            records.append(
                {
                    "case_id": case["id"],
                    "candidate_ids": list(candidate_ids),
                    "candidate_recall_at_2k": candidate_recall_at_k(candidate_ids, gold_ids, top_k),
                    "precision_at_k": precision_at_k(result_ids, gold_ids, top_k),
                    "recall_at_k": recall_at_k(result_ids, gold_ids, top_k),
                    "latency_ms": round(elapsed_ms, 2),
                }
            )

    return {
        "cases": records,
        "candidate_recall_at_2k": round(
            sum(item["candidate_recall_at_2k"] for item in records) / len(records), 4
        ),
        "precision_at_k": round(sum(item["precision_at_k"] for item in records) / len(records), 4),
        "recall_at_k": round(sum(item["recall_at_k"] for item in records) / len(records), 4),
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "max_candidate_pool": max_pool_size,
        "modeled_calls": dict(counters),
        "actual_external_calls": 0,
    }


def run_lightmem_search_eval() -> dict:
    dataset = build_lightmem_search_cases()
    with tempfile.TemporaryDirectory(prefix="lantai-lightmem-eval-") as temp_dir:
        database_path = Path(temp_dir) / "eval.sqlite"
        engine = create_engine(
            URL.create("sqlite", database=str(database_path)),
            connect_args={"check_same_thread": False},
        )
        SQLModel.metadata.create_all(engine)
        with engine.connect() as connection:
            init_fts(connection.connection.driver_connection)
        try:
            with Session(engine) as session:
                for memory in dataset["memories"]:
                    session.add(
                        MemoryItem(
                            id=memory["id"],
                            content=memory["content"],
                            key=memory["id"],
                            memory_type="semantic",
                            lane=memory["lane"],
                            domain="user",
                            status="active",
                            user_id=None,
                            valid_from=(
                                datetime.fromisoformat(memory["valid_from"])
                                if memory.get("valid_from")
                                else None
                            ),
                            valid_to=(
                                datetime.fromisoformat(memory["valid_to"])
                                if memory.get("valid_to")
                                else None
                            ),
                        )
                    )
                    session.flush()
                    sync_fts(session, memory["id"], memory["content"])
                for edge in dataset.get("edges", []):
                    session.add(
                        MemoryEdge(
                            id=edge["id"],
                            source_memory_id=edge["source"],
                            target_memory_id=edge["target"],
                            relation=edge["relation"],
                            confidence=edge["confidence"],
                        )
                    )
                session.commit()

            old_counts = {
                "query_plan_requests": 0,
                "legacy_intent_requests": 0,
                "embedding_batches": 0,
                "reranker_requests": 0,
                "max_reranker_documents": 0,
            }
            new_counts = dict(old_counts)
            graph_counts = dict(old_counts)
            legacy = _evaluate_path(
                enabled=False, dataset=dataset, engine=engine, counters=old_counts
            )
            lightmem = _evaluate_path(
                enabled=True,
                graph_enabled=False,
                dataset=dataset,
                engine=engine,
                counters=new_counts,
            )
            lightmem_graph = _evaluate_path(
                enabled=True,
                graph_enabled=True,
                dataset=dataset,
                engine=engine,
                counters=graph_counts,
            )
            return {
                "dataset": dataset["name"],
                "case_count": len(dataset["cases"]),
                "top_k": dataset["top_k"],
                "provider_mode": "deterministic local test doubles; no outbound calls",
                "legacy": legacy,
                "lightmem_enabled": lightmem,
                "lightmem_graph_enabled": lightmem_graph,
                "comparison": {
                    "lightmem_vs_legacy": _compare_paths(lightmem, legacy),
                    "lightmem_graph_vs_legacy": _compare_paths(lightmem_graph, legacy),
                },
            }
        finally:
            engine.dispose()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(run_lightmem_search_eval(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
