"""Repeated forgetting evaluations remain visible at the CLI boundary."""

import json
import sys

import pytest


@pytest.mark.parametrize("check_mode", [False, True], ids=["normal", "check"])
def test_text_repeats_print_each_real_run_and_summary(
    param_env, tmp_path, check_mode, monkeypatch, capsys
):
    from scripts import run_forgetting_quality

    argv = ["run_forgetting_quality.py", "--repeats", "2", "--out", str(tmp_path)]
    if check_mode:
        argv.append("--check")
    monkeypatch.setattr(sys, "argv", argv)

    assert run_forgetting_quality.main() == 0

    output = capsys.readouterr().out
    metric_key = "metrics.fresh_recall_rate" if check_mode else "fresh_recall_rate"
    assert f'"{metric_key}"' in output
    summary, _ = json.JSONDecoder().raw_decode(output[output.index("{") :])
    recall = summary[metric_key]
    assert recall["n"] == 2
    assert recall["mean"] == 1.0
    assert recall["variance"] == 0.0
    if check_mode:
        assert summary["answer.overall_hit_rate"]["n"] == 2

    runs = [json.loads(block.split("\n```", 1)[0]) for block in output.split("```json\n")[1:]]
    assert len(runs) == 2
    for run in runs:
        assert run["metrics"]["fresh_recall_rate"] == 1.0
        assert len(run["per_query"]) == 94
    if not check_mode:
        paths = list(tmp_path.glob("*.md"))
        assert len(paths) == 1
        assert paths[0].read_text(encoding="utf-8") == output.rstrip("\n")


def test_default_json_keeps_the_single_run_metrics_shape(param_env, monkeypatch, capsys):
    from scripts import run_forgetting_quality

    monkeypatch.setattr(sys, "argv", ["run_forgetting_quality.py", "--json"])

    assert run_forgetting_quality.main() == 0

    output = json.loads(capsys.readouterr().out)
    assert set(output) == {
        "sample_count",
        "stale_hit_rate",
        "typo_recall_rate",
        "typo_mid_recall_rate",
        "paraphrase_recall_rate",
        "fresh_recall_rate",
        "temporal_order_accuracy",
        "superseded_order_accuracy",
        "superseded_residual_rate",
    }
    assert output["sample_count"] == 94
    assert output["fresh_recall_rate"] == 1.0


def test_json_repeats_keep_metrics_and_each_real_run(param_env, monkeypatch, capsys):
    from scripts import run_forgetting_quality

    monkeypatch.setattr(sys, "argv", ["run_forgetting_quality.py", "--json", "--repeats", "2"])

    assert run_forgetting_quality.main() == 0

    output = json.loads(capsys.readouterr().out)
    assert output["fresh_recall_rate"] == 1.0
    assert len(output["repeat_runs"]) == 2
    for run in output["repeat_runs"]:
        assert run["metrics"]["fresh_recall_rate"] == 1.0
        assert len(run["per_query"]) == 94
    recall = output["repeat_summary"]["fresh_recall_rate"]
    assert recall["n"] == 2
    assert recall["mean"] == 1.0
    assert recall["variance"] == 0.0


@pytest.mark.parametrize(
    ("top_k", "exit_code", "expected_recall"),
    [(5, 0, 1.0), (0, 1, 0.0)],
    ids=["pass", "fail"],
)
def test_check_json_repeats_expose_each_real_run_and_summary(
    top_k, exit_code, expected_recall, monkeypatch, capsys
):
    from scripts import run_forgetting_quality

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_forgetting_quality.py",
            "--check",
            "--json",
            "--repeats",
            "2",
            "--top-k",
            str(top_k),
        ],
    )

    assert run_forgetting_quality.main() == exit_code

    output = json.loads(capsys.readouterr().out)
    assert len(output["repeat_runs"]) == 2
    for run in output["repeat_runs"]:
        assert run["metrics"]["fresh_recall_rate"] == expected_recall
        assert len(run["per_query"]) == 94
    recall = output["repeat_summary"]["metrics.fresh_recall_rate"]
    assert recall["n"] == 2
    assert recall["mean"] == expected_recall
    assert recall["variance"] == 0.0
