"""Pure L1 metrics over rendered evidence, independent of service execution."""

from __future__ import annotations

import unicodedata


def normalize_frame(evidence: list[str]) -> tuple[str, ...]:
    """Compare content multisets, ignoring order and Unicode/whitespace variance.

    Input is the renderer's visible, truncated content, without the line's
    score/date header or fence attributes. Content dates, negation, historical
    markers and duplicate entries are retained. Equality has no fuzzy threshold.
    """
    return tuple(sorted(" ".join(unicodedata.normalize("NFKC", s).split()) for s in evidence))


def compute_pair_metrics(rows: list[dict]) -> dict:
    """A successful empty frame is valid; any failed/missing world excludes its pair."""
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
    return {
        "total_pairs": total,
        "valid_pairs": count,
        "missing_pairs": total - count,
        "missing_worlds": missing_worlds,
        "pair_coverage": count / total if total else None,
        "world_coverage": (2 * total - missing_worlds) / (2 * total) if total else None,
        "pair_acc": sum(bool(r["a"]["correct"]) and bool(r["b"]["correct"]) for r in valid) / count
        if count
        else None,
        "one_sided_rate": sum(bool(r["a"]["correct"]) != bool(r["b"]["correct"]) for r in valid)
        / count
        if count
        else None,
        "individual_acc": sum(bool(r[s]["correct"]) for r in valid for s in ("a", "b"))
        / (2 * count)
        if count
        else None,
        "same_frame_rate": sum(
            normalize_frame(r["a"]["evidence"]) == normalize_frame(r["b"]["evidence"])
            for r in valid
        )
        / count
        if count
        else None,
    }
