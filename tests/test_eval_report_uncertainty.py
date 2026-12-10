"""Public evaluation reports expose uncertainty without changing point estimates."""

import pytest

from lantai.eval.answer_quality import compute_answer_metrics
from lantai.eval.autodream_quality import run_quality_evaluation
from lantai.eval.longmemeval import aggregate_metrics


def test_answer_offline_repeats_have_real_runs_and_variance():
    from lantai.eval.offline import run_offline_eval

    result = run_offline_eval(judge="rule", repeats=2)
    assert len(result["repeat_runs"]) == 2
    assert result["repeat_summary"]["answer.overall_hit_rate"]["variance"] == 0
    assert result["repeat_summary"]["answer.overall_hit_rate"]["n"] == 2


def test_answer_interval_uses_questions_as_clusters():
    report = compute_answer_metrics(
        [
            {"category": "fact", "answer": {"points": 2, "hit_points": 2, "hit_rate": 1.0}},
            {"category": "fact", "answer": {"points": 2, "hit_points": 0, "hit_rate": 0.0}},
        ]
    )
    assert report["overall_hit_rate"] == 0.5
    assert report["overall_hit_rate_ci"] == (0.0, 1.0)
    assert report["low_power"] is True


def test_autodream_repeats_keep_denominators_and_report_variance():
    report = run_quality_evaluation(repeats=2)
    assert len(report["repeat_runs"]) == 2
    assert report["repeat_summary"]["current"]["bad_merge_rate"]["variance"] == 0
    assert report["current"]["bad_merge_rate_ci"] is not None
    with pytest.raises(ValueError):
        run_quality_evaluation(repeats=0)


def test_longmemeval_intervals_keep_gate_skips_in_denominator():
    rows = [
        {
            "question_id": str(i),
            "question_type": "single-session-user",
            "hit_at_5": i < 5,
            "hit_at_2": False,
            "gate_skipped": i >= 5,
            "coverage_full": True,
        }
        for i in range(10)
    ]
    report = aggregate_metrics(rows)
    assert report["recall_at_5_all"] == 0.5
    assert report["recall_at_5_all_ci"][0] < 0.5 < report["recall_at_5_all_ci"][1]
    assert report["low_power"] is True
