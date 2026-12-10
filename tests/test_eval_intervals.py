"""评测区间的独立算例：固定值来自 Wilson 公式与已知样本。"""

import pytest

from lantai.eval.intervals import cluster_bootstrap, summarize_repeats, wilson


def test_wilson_known_small_sample_boundaries():
    assert round(wilson(5, 5)[0], 3) == 0.566
    assert round(wilson(0, 5)[1], 3) == 0.434
    assert round(wilson(10, 10)[0], 3) == 0.722
    assert wilson(0, 0) is None


def test_cluster_bootstrap_is_seeded_and_resamples_whole_clusters():
    rows = [
        {"group": "a", "value": 0},
        {"group": "a", "value": 1},
        {"group": "b", "value": 1},
        {"group": "b", "value": 1},
    ]

    def stat(sample):
        return sum(row["value"] for row in sample) / len(sample)

    interval = cluster_bootstrap(rows, "group", stat, n=1000, seed=17)
    assert interval == cluster_bootstrap(rows, "group", stat, n=1000, seed=17)
    assert interval[0] <= 0.75 <= interval[1]
    assert cluster_bootstrap([], "group", stat) is None


def test_repeat_summary_reports_mean_variance_and_bounds():
    summary = summarize_repeats([0.5, 1.0, 0.0])
    assert summary["mean"] == 0.5
    assert summary["stdev"] == 0.5
    assert summary["min"] == 0.0 and summary["max"] == 1.0
    assert summary["ci95"][0] <= summary["mean"] <= summary["ci95"][1]
    assert summary["low_power"] is True
    assert summarize_repeats([]) is None


def test_one_repeat_does_not_claim_measured_variance():
    summary = summarize_repeats([1.0])
    assert summary["stdev"] is None
    assert summary["variance"] is None
    assert summary["ci95"] is None


@pytest.mark.parametrize("args", [(1, 0), (-1, 4), (1.5, 2), (True, 2)])
def test_invalid_binomial_counts_are_rejected(args):
    with pytest.raises(ValueError):
        wilson(*args)
