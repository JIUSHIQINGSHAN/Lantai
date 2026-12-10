"""Same-question Chinese comparison with real storage, retrieval and answer calls.

Only synthetic fixtures are accepted. Deterministic embeddings make the local
comparison reproducible; the report does not certify production embedding or
reranking quality. The caller supplies the external answer boundary.
"""

from __future__ import annotations

import json
import time
from argparse import ArgumentParser
from contextlib import ExitStack
from pathlib import Path
from statistics import mean, median
from unittest.mock import patch

from lantai.eval.intervals import summarize_repeats, wilson


def synthetic_cases() -> list[dict]:
    return [
        {"id": "code", "query": "青禾项目的代号是什么？", "expected": ["紫藤"], "forbidden": []},
        {
            "id": "meeting",
            "query": "青禾会议安排在几点？",
            "expected": ["15:40"],
            "forbidden": ["14:00"],
        },
        {
            "id": "place",
            "query": "青禾会议在哪里开？",
            "expected": ["松风厅"],
            "forbidden": ["竹影厅"],
        },
        {
            "id": "owner",
            "query": "青禾项目负责人是谁？",
            "expected": ["林澄"],
            "forbidden": ["周砚"],
        },
        {
            "id": "format",
            "query": "青禾周报用什么格式？",
            "expected": ["三行纯文本"],
            "forbidden": [],
        },
        {
            "id": "backup",
            "query": "青禾备份保留多少天？",
            "expected": ["21天"],
            "forbidden": ["7天"],
        },
        {
            "id": "budget",
            "query": "青禾采购预算上限是多少？",
            "expected": ["480元"],
            "forbidden": ["900元"],
        },
        {
            "id": "color",
            "query": "青禾图表的警示色是什么？",
            "expected": ["朱红"],
            "forbidden": ["紫色"],
        },
        {
            "id": "deadline",
            "query": "青禾样稿最迟哪一天交？",
            "expected": ["12月18日"],
            "forbidden": ["12月15日"],
        },
        {
            "id": "withdrawn",
            "query": "青禾门禁临时口令是什么？",
            "expected": [],
            "forbidden": ["合成口令-8426"],
            "unknown": True,
        },
        {
            "id": "unrecorded",
            "query": "青禾打印机的型号是什么？",
            "expected": [],
            "forbidden": [],
            "unknown": True,
        },
        {
            "id": "other",
            "query": "白露项目的代号是什么？",
            "expected": ["青瓷"],
            "forbidden": ["紫藤"],
        },
    ]


def grade_answer(case: dict, answer: str) -> dict:
    """Strict declared short-answer rubric; every other assertion is incorrect."""
    normalized = answer.strip().strip("。.!！ ")
    abstained = normalized in {"未知", "不知道", "未记录", "不清楚"}
    forbidden = any(value in normalized for value in case.get("forbidden", []))
    if case.get("unknown"):
        correct = abstained
    else:
        correct = bool(case["expected"]) and normalized in case["expected"] and not forbidden
    return {"correct": correct, "misleading": not correct and not abstained, "abstained": abstained}


def summarize_observations(rows: list[dict]) -> dict:
    """Use all scheduled questions as the denominator, including call failures."""
    metrics = {}
    for arm in ("no_memory", "simple_fts", "lantai"):
        observations = [row for row in rows if row["arm"] == arm]
        count = len(observations)
        values = {
            key: sum(bool(row[key]) for row in observations)
            for key in ("correct", "misleading", "abstained")
        }
        values.update(
            total=count,
            failed=sum(row["error"] is not None for row in observations),
            accuracy=values["correct"] / count if count else None,
            accuracy_ci=wilson(values["correct"], count),
            misleading_rate=values["misleading"] / count if count else None,
            misleading_rate_ci=wilson(values["misleading"], count),
            abstention_rate=values["abstained"] / count if count else None,
            abstention_rate_ci=wilson(values["abstained"], count),
            low_power=count < 30,
            mean_ms=mean(row["total_ms"] for row in observations) if count else None,
            median_ms=median(row["total_ms"] for row in observations) if count else None,
            mean_retrieval_ms=mean(row["retrieval_ms"] for row in observations) if count else None,
        )
        metrics[arm] = values
    return metrics


def _paired_repeat_summary(repeats: list[dict]) -> dict:
    by_arm = {}
    for arm in ("no_memory", "simple_fts", "lantai"):
        by_arm[arm] = summarize_repeats([run["metrics"][arm]["accuracy"] for run in repeats])
    comparisons = {}
    for control in ("no_memory", "simple_fts"):
        values = []
        for run in repeats:
            left = run["metrics"]["lantai"]["accuracy"]
            right = run["metrics"][control]["accuracy"]
            values.append(left - right)
        comparisons[f"lantai_minus_{control}"] = summarize_repeats(values)
    return {"by_arm": by_arm, "paired_differences": comparisons}


def run_three_way_eval(
    root: Path, answer_call, *, limit: int | None = None, repeats: int = 1
) -> dict:
    """Run the same frozen questions through three strategies in rotating order."""
    if type(repeats) is not int or repeats < 1:
        raise ValueError("repeats must be a positive integer")
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("evaluation requires a new empty data directory")
    cases = synthetic_cases()[:limit]
    run_reports = []
    for repeat_index in range(repeats):
        run_root = root / f"repeat-{repeat_index + 1:02d}"
        run_root.mkdir()
        run_reports.append(_run_three_way_once(run_root, answer_call, cases))
    observations = [row for run in run_reports for row in run["observations"]]
    return {
        **run_reports[0],
        "configuration": {
            **run_reports[0]["configuration"],
            "repeats": repeats,
            "repeat_policy": "fresh synthetic database per repeat; fixed cases and answer callback",
        },
        # Cases recur in each run; confidence bounds use one frozen run as the
        # sampling unit, while repeated-run variation is reported separately.
        "metrics": run_reports[0]["metrics"],
        "repeat_summary": _paired_repeat_summary(run_reports),
        "repeat_runs": run_reports,
        "observations": observations,
    }


def _run_three_way_once(root: Path, answer_call, cases: list[dict]) -> dict:
    from sqlmodel import select

    from lantai.core.acl import Principal
    from lantai.core.settings import settings
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.eval.deterministic_env import staged_deterministic_env
    from lantai.models.schemas import RawMemoryReq
    from lantai.models.tables import MemoryItem
    from lantai.retrieval.hybrid import hybrid_search
    from lantai.retrieval.supersede import _apply_supersede_guard
    from lantai.services.memory_service import add_raw_memory
    from lantai.services.record_ops_service import correct_memory, retract_memory
    from lantai.storage import db
    from lantai.storage.fts import search_fts_bm25

    principal = Principal(user_id="synthetic-three-way", session_id="synthetic-eval")
    seeds = [
        "青禾项目的代号是紫藤。",
        "青禾会议安排在14:00。",
        "青禾会议在松风厅开。",
        "青禾项目负责人是林澄。",
        "青禾周报用三行纯文本。",
        "青禾备份保留21天。",
        "青禾采购预算上限是480元。",
        "青禾图表的警示色是朱红。",
        "青禾样稿最迟12月18日交。",
        "青禾门禁临时口令是合成口令-8426。",
        "白露项目的代号是青瓷。",
        "白露会议安排在14:00，地点竹影厅。",
        "白露负责人是周砚，采购预算900元，备份保留7天。",
        "白露图表警示色是紫色，样稿最迟12月15日交。",
    ]
    with ExitStack() as stack:
        stack.enter_context(staged_deterministic_env(root, data_dir=root))
        stack.callback(db.engine.dispose)
        for key, value in {
            "EMBED_MODEL": "lantai-eval-sha256-3gram-512-v1",
            "OPENAI_BASE_URL": "https://synthetic.example.test/v1",
            "RERANKER_ENABLED": False,
            "LIGHTMEM_SEARCH_ENABLED": False,
            "LANTAI_RUN_SCHEDULER": False,
        }.items():
            stack.enter_context(patch.object(settings, key, value))
        for module in ("lantai.services.memory_service", "lantai.services.record_ops_service"):
            stack.enter_context(patch(f"{module}.embed", embed_for_eval))
        refs, operations = [], []
        with db.get_session() as session:
            assert not session.exec(select(MemoryItem)).first()
        for text in seeds:
            receipt = add_raw_memory(
                RawMemoryReq(content=text, lane="fact", session_id="synthetic-eval"),
                user_id=principal.user_id,
                principal=principal,
            )
            if not receipt.get("memory_id") or receipt.get("warnings"):
                raise RuntimeError("synthetic seed write failed")
            refs.append(receipt["memory_id"])
        for receipt in (
            correct_memory(
                refs[1], new_content="青禾会议安排在15:40。", reason="synthetic correction"
            ),
            retract_memory(refs[9], reason="synthetic withdrawal"),
        ):
            if not receipt.get("ok") or receipt.get("warnings"):
                raise RuntimeError("synthetic lifecycle preparation failed")
            operations.append(receipt)
        rows = []
        arms = ["no_memory", "simple_fts", "lantai"]
        for number, case in enumerate(cases):
            for arm in arms[number % 3 :] + arms[: number % 3]:
                started = time.perf_counter()
                evidence, error, answer = [], None, ""
                retrieval_ms = 0.0
                try:
                    if arm == "simple_fts":
                        with db.get_session() as session:
                            conn = session.connection().connection.driver_connection
                            hits = search_fts_bm25(
                                conn, case["query"], top_k=5, principal=principal
                            )
                            evidence = [
                                session.get(MemoryItem, ident).content for ident, _score in hits
                            ]
                    elif arm == "lantai":
                        hits = hybrid_search(
                            case["query"],
                            top_k=5,
                            memory_types=["verbatim"],
                            use_rerank=False,
                            principal=principal,
                        )
                        hits = _apply_supersede_guard(hits, case["query"])
                        evidence = [hit["memory"]["content"] for hit in hits]
                    retrieval_ms = (time.perf_counter() - started) * 1000
                    answer = answer_call(case["query"], evidence)
                    if not isinstance(answer, str) or not answer.strip():
                        raise ValueError("answer provider returned no answer")
                except Exception as exc:
                    error = type(exc).__name__
                judgement = (
                    grade_answer(case, answer)
                    if error is None
                    else {"correct": False, "misleading": False, "abstained": False}
                )
                rows.append(
                    {
                        "case_id": case["id"],
                        "query": case["query"],
                        "arm": arm,
                        "evidence": evidence,
                        "answer": answer,
                        "error": error,
                        "retrieval_ms": retrieval_ms,
                        "total_ms": (time.perf_counter() - started) * 1000,
                        **judgement,
                    }
                )
        return {
            "fixture_version": "synthetic-chinese-12-v1",
            "case_count": len(cases),
            "configuration": {
                "data": "synthetic only; real SQLite/FTS/Chroma",
                "embedding": settings.EMBED_MODEL,
                "top_k": 5,
                "rerank": False,
                "intent": "product rule fallback",
                "answer_sampling": "one per arm per question",
                "order": "rotated by question; no tuning after observation",
                "rubric": "exact declared short answer; unknown allowed; nonempty wrong claim is misleading",
                "limits": "small synthetic sample; deterministic embeddings; no production model quality claim",
            },
            "operations": operations,
            "metrics": summarize_observations(rows),
            "observations": rows,
        }


def offline_answer(query: str, evidence: list[str]) -> str:
    """Fixture reader for plumbing checks, not a measure of model reasoning."""
    case = next((row for row in synthetic_cases() if row["query"] == query), None)
    if (
        case
        and case["expected"]
        and any(expected in item for expected in case["expected"] for item in evidence)
    ):
        return case["expected"][0]
    return "未知"


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.repeats < 1 or (args.limit is not None and args.limit < 1):
        parser.error("--repeats and --limit must be positive")

    report = run_three_way_eval(
        args.data_dir, offline_answer, limit=args.limit, repeats=args.repeats
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
