"""Hand-calculated paired evidence metrics; no service or model substitutes."""

import pytest

from lantai.eval.paired_metrics import compute_pair_metrics, normalize_frame


def test_hand_calculated_metrics_and_missing_coverage():
    def side(correct, frame):
        return {"correct": correct, "evidence": frame}

    rows = [
        {"a": side(True, ["A"]), "b": side(True, ["B"])},
        {"a": side(True, ["A"]), "b": side(False, ["A"])},
        {"a": side(False, ["B"]), "b": side(True, ["B"])},
        {"a": side(False, []), "b": side(False, [])},
        {"a": side(True, ["A"]), "b": {"error": "worker failed", "evidence": None}},
    ]
    result = compute_pair_metrics(rows)
    assert {k: v for k, v in result.items() if not k.endswith("_ci")} == {
        "total_pairs": 5,
        "valid_pairs": 4,
        "missing_pairs": 1,
        "missing_worlds": 1,
        "pair_coverage": 0.8,
        "world_coverage": 0.9,
        "pair_acc": 0.25,
        "low_power": True,
        "one_sided_rate": 0.5,
        "individual_acc": 0.5,
        "same_frame_rate": 0.75,
    }
    assert result["pair_acc_ci"] == pytest.approx((0.0455873, 0.6993582))
    assert result["individual_acc_ci"] == pytest.approx((0.125, 0.875))


def test_empty_and_all_missing_have_no_accuracy():
    for rows in ([], [{"a": {"evidence": None}, "b": {"evidence": None}}]):
        metrics = compute_pair_metrics(rows)
        for key in ("pair_acc", "one_sided_rate", "individual_acc", "same_frame_rate"):
            assert metrics[key] is None
    assert compute_pair_metrics(rows)["missing_worlds"] == 2


def test_normalization_keeps_negation_dates_duplicates_and_historical_markers():
    assert normalize_frame(["Ａ  B", "C\nD"]) == ("A B", "C D")
    for other in (["启用"], ["未启用", "未启用"], ["[仅作历史] 未启用"], ["2026-01-01 未启用"]):
        assert normalize_frame(["未启用"]) != normalize_frame(other)


def test_unchanged_default_frame_can_only_get_one_side_right():
    row = {"a": {"evidence": ["A"], "correct": True}, "b": {"evidence": ["A"], "correct": False}}
    metrics = compute_pair_metrics([row])
    assert metrics["pair_acc"] == 0
    assert metrics["one_sided_rate"] == 1
    assert metrics["same_frame_rate"] == 1
    assert metrics["pair_acc_ci"] == pytest.approx((0.0, 0.7934507))
    assert metrics["one_sided_rate_ci"] == pytest.approx((0.2065493, 1.0))
    assert metrics["same_frame_rate_ci"] == pytest.approx((0.2065493, 1.0))


def test_individual_interval_keeps_worlds_in_their_pair():
    rows = [
        {"a": {"evidence": [], "correct": True}, "b": {"evidence": [], "correct": True}},
        {"a": {"evidence": [], "correct": False}, "b": {"evidence": [], "correct": False}},
    ]
    metrics = compute_pair_metrics(rows)
    assert metrics["individual_acc_ci"] == (0.0, 1.0)
    assert metrics["one_sided_rate_ci"] == (0.0, 0.6576197724933469)
    assert metrics["same_frame_rate_ci"] == pytest.approx((0.3423802, 1.0))
    assert metrics["pair_coverage_ci"] == pytest.approx((0.3423802, 1.0))
