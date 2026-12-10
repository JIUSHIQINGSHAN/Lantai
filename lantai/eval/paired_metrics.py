"""Pure L1 metrics over rendered evidence, independent of service execution."""

from __future__ import annotations

import unicodedata

from lantai.eval.intervals import cluster_bootstrap, wilson


def normalize_frame(evidence: list[str]) -> tuple[str, ...]:
    """Compare content multisets, ignoring order and Unicode/whitespace variance.

    Input is the renderer's visible, truncated content, without the line's
    score/date header or fence attributes. Content dates, negation, historical
    markers and duplicate entries are retained. Equality has no fuzzy threshold.
    """
    return tuple(sorted(" ".join(unicodedata.normalize("NFKC", s).split()) for s in evidence))


def _paired_interval(rows: list[dict], value_fn, *, n: int = 10_000) -> tuple[float, float] | None:
    samples = [{"pair": index, "value": value_fn(row)} for index, row in enumerate(rows)]
    return cluster_bootstrap(
        samples,
        "pair",
        lambda selected: sum(row["value"] for row in selected) / len(selected),
        n=n,
        seed=0,
    )


def compute_pair_metrics(rows: list[dict]) -> dict:
    """A successful empty frame is valid; any failed/missing world excludes its pair.

    Marginal binomial rates use Wilson intervals. The individual accuracy interval
    resamples whole pairs, so two worlds are never treated as independent samples.
    """
    valid = []
    missing_worlds = 0
    for row in rows:
        missing = sum(
            row.get(side, {}).get("evidence") is None or bool(row.get(side, {}).get("error"))
            for side in ("a", "b")
        )
        missing_worlds += missing
        if not missing:
            valid.append(row)
    total, count = len(rows), len(valid)
    pair_successes = sum(bool(r["a"]["correct"]) and bool(r["b"]["correct"]) for r in valid)
    individual_successes = sum(bool(r[s]["correct"]) for r in valid for s in ("a", "b"))
    one_sided = sum(bool(r["a"]["correct"]) != bool(r["b"]["correct"]) for r in valid)
    same_frame = sum(
        normalize_frame(r["a"]["evidence"]) == normalize_frame(r["b"]["evidence"]) for r in valid
    )
    return {
        "total_pairs": total,
        "valid_pairs": count,
        "missing_pairs": total - count,
        "missing_worlds": missing_worlds,
        "pair_coverage": count / total if total else None,
        "pair_coverage_ci": wilson(count, total),
        "world_coverage": (2 * total - missing_worlds) / (2 * total) if total else None,
        "pair_acc": pair_successes / count if count else None,
        "pair_acc_ci": wilson(pair_successes, count),
        "low_power": count < 30,
        "one_sided_rate": one_sided / count if count else None,
        "one_sided_rate_ci": wilson(one_sided, count),
        "individual_acc": individual_successes / (2 * count) if count else None,
        "individual_acc_ci": _paired_interval(
            valid, lambda row: (bool(row["a"]["correct"]) + bool(row["b"]["correct"])) / 2
        ),
        "same_frame_rate": same_frame / count if count else None,
        "same_frame_rate_ci": wilson(same_frame, count),
    }
