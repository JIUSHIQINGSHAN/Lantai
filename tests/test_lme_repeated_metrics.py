"""Repeated LongMemEval reports preserve questions and fail closed on missing runs."""

import pytest

from lantai.eval.longmemeval import aggregate_repeated_metrics


def test_repeat_report_keeps_denominators_and_identifies_flips():
    first = [
        {"question_id": "a", "question_type": "single-session-user", "hit_at_5": True},
        {"question_id": "b", "question_type": "single-session-user", "hit_at_5": False},
    ]
    second = [{**row, "hit_at_5": False} for row in first]
    result = aggregate_repeated_metrics([first, second])
    assert result["repeat_summary"]["recall_at_5_all"]["mean"] == 0.25
    assert result["repeat_summary"]["recall_at_5_all"]["n"] == 2
    assert [run["n"] for run in result["repeat_runs"]] == [2, 2]
    assert result["flip_ids"] == ["a"]
    with pytest.raises(ValueError, match="align"):
        aggregate_repeated_metrics([first, second[:1]])
    with pytest.raises(ValueError):
        aggregate_repeated_metrics([])
