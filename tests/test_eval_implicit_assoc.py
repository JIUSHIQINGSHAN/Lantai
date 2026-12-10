"""Synthetic implicit associations exercise real storage and injection."""

from lantai.eval.implicit_assoc import run_implicit_eval
from lantai.eval.implicit_assoc_cases import CASES, validate_cases


def test_cases_are_thirty_distinct_implicit_constraints():
    assert len(CASES) == 30
    assert sum(c["kind"] == "composition" for c in CASES) >= 15
    assert validate_cases(CASES) == []


def test_four_arms_separate_storage_delivery_and_unknown_usage(tmp_path):
    report = run_implicit_eval(tmp_path, limit=2)
    assert len(report["arms"]) == 4
    for arm, result in report["arms"].items():
        assert result["stored"]["successes"] == result["stored"]["total"] == 2
        assert result["used"] is None
        assert result["delivered"]["ci95"] is not None
        if arm.startswith("resident_on"):
            assert result["delivered"]["successes"] == 2
    assert all(row["used"] is None for row in report["observations"])
