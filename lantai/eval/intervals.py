"""Small-sample confidence intervals for offline evaluation reports."""

from __future__ import annotations

import math
import random
import statistics
from collections import defaultdict
from collections.abc import Callable, Sequence


def wilson(
    successes: int, total: int, *, z: float = 1.959963984540054
) -> tuple[float, float] | None:
    """Two-sided Wilson score interval for a binomial proportion."""
    if (
        type(total) is not int
        or type(successes) is not int
        or total < 0
        or successes < 0
        or successes > total
        or not math.isfinite(z)
        or z <= 0
    ):
        raise ValueError("require 0 <= successes <= total")
    if total == 0:
        return None
    p = successes / total
    z2 = z * z
    denominator = 1 + z2 / total
    center = (p + z2 / (2 * total)) / denominator
    margin = z * ((p * (1 - p) / total + z2 / (4 * total * total)) ** 0.5) / denominator
    return max(0.0, center - margin), min(1.0, center + margin)


def compare_intervals(current: Sequence[float] | None, baseline: Sequence[float] | None) -> str:
    """Describe direction only for disjoint intervals; this is never a safety gate."""
    if current is None or baseline is None:
        return "证据不足"
    for interval in (current, baseline):
        if (
            len(interval) != 2
            or not all(math.isfinite(value) for value in interval)
            or interval[0] > interval[1]
        ):
            raise ValueError("intervals must contain two ordered finite bounds")
    if current[1] < baseline[0]:
        return "下降"
    if current[0] > baseline[1]:
        return "上升"
    return "无法区分"


def cluster_bootstrap(
    rows: Sequence[dict],
    cluster_key: str,
    stat: Callable[[list[dict]], float],
    *,
    n: int = 10_000,
    seed: int = 0,
    confidence: float = 0.95,
) -> tuple[float, float] | None:
    """Percentile bootstrap by whole cluster, retaining within-cluster pairing."""
    if not rows:
        return None
    if type(n) is not int or n < 1 or not 0 < confidence < 1:
        raise ValueError("n must be positive and confidence between 0 and 1")
    grouped: dict[object, list[dict]] = defaultdict(list)
    for row in rows:
        if cluster_key not in row:
            raise ValueError(f"missing cluster key: {cluster_key}")
        grouped[row[cluster_key]].append(row)
    clusters = list(grouped.values())
    rng = random.Random(seed)
    samples = []
    for _ in range(n):
        sampled = [rng.choice(clusters) for _ in clusters]
        samples.append(float(stat([row for cluster in sampled for row in cluster])))
    samples.sort()
    tail = (1 - confidence) / 2
    low = samples[min(n - 1, int(tail * n))]
    high = samples[min(n - 1, int((1 - tail) * n))]
    return low, high


def summarize_repeats(values: Sequence[float]) -> dict | None:
    """Describe repeated estimates; report variability, not a false SE over cases."""
    if not values:
        return None
    numbers = [float(value) for value in values]
    return {
        "n": len(numbers),
        "mean": statistics.mean(numbers),
        "stdev": statistics.stdev(numbers) if len(numbers) > 1 else None,
        "variance": statistics.variance(numbers) if len(numbers) > 1 else None,
        "min": min(numbers),
        "max": max(numbers),
        "ci95": (
            cluster_bootstrap(
                [{"repeat": i, "value": value} for i, value in enumerate(numbers)],
                "repeat",
                lambda sample: statistics.mean(row["value"] for row in sample),
                n=10_000,
                seed=0,
            )
            if len(numbers) > 1
            else None
        ),
        "low_power": len(numbers) < 30,
    }
