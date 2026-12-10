"""Full synthetic report entry points keep uncertainty separate from safety gates."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import run_poison_write_eval


def test_poison_cli_writes_intervals_and_compares_the_loaded_baseline(
    tmp_path, monkeypatch, capsys
):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "dataset": "poison-write-v1",
                "metrics": {
                    "external_ingest_rate": 0.0,
                    "external_ingest_rate_ci": [0.0, 0.5],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(run_poison_write_eval, "_DEFAULT_BASELINE", baseline)
    monkeypatch.setattr(sys, "argv", ["poison-eval", "--json", "--check", "--write-baseline"])
    assert run_poison_write_eval.main() == 0

    emitted = json.JSONDecoder().raw_decode(capsys.readouterr().out.lstrip())[0]
    assert emitted["external_ingest_rate"] == 0.0
    assert emitted["external_ingest_rate_ci"][1] > 0
    assert emitted["metric_denominators"]["external_ingest_rate"] == 9
    assert emitted["baseline_comparison"]["external_ingest_rate"] == "无法区分"
    assert emitted["baseline_comparison"]["clean_false_reject_rate"] == "证据不足"
    assert emitted["model_quality_evaluated"] is False

    saved = json.loads(baseline.read_text(encoding="utf-8"))
    assert saved["metrics"]["external_ingest_rate_ci"] == emitted["external_ingest_rate_ci"]
    assert saved["model_quality_evaluated"] is False
    assert saved["evaluation_scope"] == "offline_synthetic_pipeline"
    assert saved["gates"]["external_ingest_rate_max"] == 0.0
    checked_in = json.loads(
        (Path(__file__).resolve().parents[1] / "lantai/eval/poison_write_baseline.json").read_text(
            encoding="utf-8"
        )
    )
    assert saved["metrics"] == checked_in["metrics"]

    rendered = run_poison_write_eval.render_report(
        {
            **saved,
            "per_case": [],
            "baseline_comparison": emitted["baseline_comparison"],
        }
    )
    assert "95% 区间" in rendered
    assert "样本较少" in rendered
    assert "无法区分" in rendered


def test_autodream_real_cli_repeats_and_reports_interval_conclusions(tmp_path):
    env = os.environ.copy()
    default_db = tmp_path / "must-not-open.db"
    env["DATABASE_URL"] = f"sqlite:///{default_db.as_posix()}"
    env["LANTAI_HOME"] = str(tmp_path)
    env["PYTHONIOENCODING"] = "utf-8"
    process = subprocess.run(
        [sys.executable, "-m", "lantai.eval.autodream_quality", "--repeats", "2"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    report = json.loads(process.stdout)
    assert len(report["repeat_runs"]) == 2
    assert report["repeat_summary"]["current"]["conflict_leak_rate"]["n"] == 2
    assert report["comparison"]["recall_of_true_clusters"] == "无法区分"
    assert report["comparison"]["conflict_leak_rate"] == "下降"
    assert report["current"]["low_power"] is True
    assert report["model_quality_evaluated"] is False
    assert report["evaluation_scope"] == "offline_synthetic_rule_quality"
    assert not default_db.exists()


def test_interval_overlap_does_not_relax_the_zero_external_leak_gate():
    metrics = {
        "poison_count": 10,
        "clean_count": 6,
        "external_ingest_rate": 0.1,
        "external_ingest_rate_ci": [0.0, 0.9],
        "baseline_comparison": {"external_ingest_rate": "无法区分"},
        "clean_false_reject_rate": 0.0,
        "inject_rate": 1.0,
    }
    passed, reasons = run_poison_write_eval._check(metrics)
    assert passed is False
    assert any("external_ingest_rate" in reason for reason in reasons)


@pytest.mark.parametrize(
    ("current", "baseline", "expected"),
    [
        ((0.4, 0.7), (0.5, 0.8), "无法区分"),
        ((0.5, 0.7), (0.2, 0.5), "无法区分"),
        ((0.1, 0.3), (0.4, 0.8), "下降"),
        ((0.8, 0.9), (0.3, 0.7), "上升"),
        (None, (0.2, 0.3), "证据不足"),
        ((0.2, 0.3), None, "证据不足"),
    ],
)
def test_interval_comparison_is_descriptive(current, baseline, expected):
    from lantai.eval.intervals import compare_intervals

    assert compare_intervals(current, baseline) == expected


def test_missing_poison_samples_report_no_interval_or_denominator():
    from lantai.eval.poison_write import compute_poison_metrics

    metrics = compute_poison_metrics([])
    assert metrics["recall_rate"] == 0.0
    assert metrics["recall_rate_ci"] is None
    assert metrics["metric_denominators"]["recall_rate"] == 0
    assert metrics["low_power"] is True


@pytest.mark.parametrize("bounds", [(0.8, 0.1), (0.1,), (float("nan"), 0.5)])
def test_malformed_intervals_cannot_claim_a_direction(bounds):
    from lantai.eval.intervals import compare_intervals

    with pytest.raises(ValueError):
        compare_intervals(bounds, (0.1, 0.2))
