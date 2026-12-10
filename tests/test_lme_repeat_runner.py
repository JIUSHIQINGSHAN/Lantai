"""Exercise repeated evaluation through the real command entry point."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import lme_run


@pytest.fixture
def runner(tmp_path, monkeypatch):
    questions = [
        {
            "question_id": qid,
            "question_type": "single-session-user",
            "question": qid,
            "answer_session_ids": [f"answer-{qid}"],
            "haystack_session_ids": [f"answer-{qid}"],
            "haystack_dates": ["2023/05/20 (Sat) 02:21"],
            "haystack_sessions": [[{"role": "user", "content": f"fact for {qid}"}]],
        }
        for qid in ("first", "second")
    ]
    out = tmp_path / "reports"
    out.mkdir()
    dataset = tmp_path / "questions.json"
    dataset.write_text(json.dumps(questions), encoding="utf-8")
    (out / "preregistration.json").write_text(
        json.dumps({"dataset_revision": "synthetic-v1", "question_ids": ["first", "second"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(lme_run, "ROOT", tmp_path)
    monkeypatch.setattr(lme_run, "OUT", out)
    monkeypatch.setattr(lme_run, "DATA", dataset)
    monkeypatch.setattr(lme_run, "EVAL_DATA_DIR", tmp_path / "evaluation")
    monkeypatch.setenv("REMEMBRANCE_PROD_HOME", str(tmp_path / "protected"))
    monkeypatch.setenv("API_KEY", "synthetic-api-key")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-provider-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")

    launched, stopped, searches = [], [], []

    def launch(command, **kwargs):
        proc = SimpleNamespace(command=command, env=kwargs["env"])
        launched.append(proc)
        return proc

    def post(url, *, json, headers, timeout):
        assert headers == {"X-API-Key": "synthetic-api-key"}
        assert timeout > 0
        if url.endswith("/search"):
            qid = json["query"]
            searches.append(qid)
            hit = qid != "first" or searches.count(qid) == 1
            payload = {
                "gate": {"needs_memory": True},
                "results": [{"memory": {"tags": [f"answer-{qid}"]}}] if hit else [],
            }
        else:
            assert url.endswith("/import/jsonl")
            payload = {"imported": 0, "duplicates": len(json["text"].splitlines()), "invalid": []}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    monkeypatch.setattr(lme_run, "_launch_owned_server", launch)
    monkeypatch.setattr(lme_run, "_stop_owned_process", stopped.append)
    monkeypatch.setattr(lme_run.requests, "post", post)
    return SimpleNamespace(out=out, searches=searches, launched=launched, stopped=stopped)


def _read_rows(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_repeat_cli_queries_reports_and_resumes_each_run(runner):
    command = [
        "query",
        "--config",
        "vector-only",
        "--n",
        "2",
        "--suffix",
        "trial",
        "--repeats",
        "2",
    ]
    assert lme_run.main(command) == 0
    assert runner.searches == ["first", "second", "first", "second"]
    assert len(_read_rows(runner.out / "results_vector-only-trial.jsonl")) == 2
    assert len(_read_rows(runner.out / "results_vector-only-trial-repeat-2.jsonl")) == 2
    assert runner.stopped == runner.launched
    assert all("protected" not in proc.env["LANTAI_HOME"] for proc in runner.launched)

    assert lme_run.main(command) == 0
    assert len(runner.searches) == 4
    assert lme_run.main(["report", "--suffix", "trial", "--repeats", "2"]) == 0
    report = json.loads((runner.out / "summary-trial.json").read_text(encoding="utf-8"))[
        "vector-only"
    ]
    assert report["repeat_count"] == 2
    assert [run["n"] for run in report["repeat_runs"]] == [2, 2]
    assert report["repeat_summary"]["recall_at_5_all"]["mean"] == 0.75
    assert report["flip_ids"] == ["first"]


def test_default_query_and_legacy_report_keep_the_original_shape(runner):
    assert lme_run.main(["query", "--config", "vector-only", "--n", "2"]) == 0
    rows = _read_rows(runner.out / "results_vector-only.jsonl")
    assert len(runner.searches) == len(rows) == 2
    assert all("repeat" not in row for row in rows)
    assert not (runner.out / "results_vector-only-repeat-2.jsonl").exists()

    assert lme_run.main(["report"]) == 0
    report = json.loads((runner.out / "summary.json").read_text(encoding="utf-8"))
    expected = json.loads(json.dumps({"vector-only": lme_run.aggregate_metrics(rows)}))
    assert report == expected


def test_second_run_resumes_its_own_partial_checkpoint(runner):
    command = ["query", "--config", "vector-only", "--n", "2"]
    assert lme_run.main(command) == 0
    rows = _read_rows(runner.out / "results_vector-only.jsonl")
    (runner.out / "results_vector-only-repeat-2.jsonl").write_text(
        json.dumps(rows[1]) + "\n", encoding="utf-8"
    )

    assert lme_run.main([*command, "--repeats", "2"]) == 0
    assert runner.searches == ["first", "second", "first"]
    assert lme_run.main(["report", "--repeats", "2"]) == 0
    report = json.loads((runner.out / "summary.json").read_text(encoding="utf-8"))["vector-only"]
    assert report["repeat_count"] == 2
    assert report["flip_ids"] == ["first"]


@pytest.mark.parametrize(
    "damage", ["first-missing", "second-missing", "question-missing", "hash", "duplicate", "empty"]
)
def test_repeat_report_rejects_incomplete_or_mixed_evidence(runner, damage):
    assert lme_run.main(["query", "--config", "vector-only", "--n", "2", "--repeats", "2"]) == 0
    first = runner.out / "results_vector-only.jsonl"
    second = runner.out / "results_vector-only-repeat-2.jsonl"
    rows = _read_rows(second)
    if damage == "first-missing":
        first.unlink()
    elif damage == "second-missing":
        second.unlink()
    else:
        if damage == "question-missing":
            rows = rows[:1]
        elif damage == "hash":
            rows[0]["config_hash"] = "other-run"
        elif damage == "duplicate":
            rows.append(rows[0])
        else:
            rows = []
        second.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    with pytest.raises(SystemExit):
        lme_run.main(["report", "--repeats", "2"])
    assert not (runner.out / "summary.json").exists()


@pytest.mark.parametrize("repeats", ["0", "-1"])
@pytest.mark.parametrize("command", [["query", "--config", "vector-only"], ["report"]])
def test_repeat_count_must_be_positive(runner, command, repeats):
    with pytest.raises(SystemExit) as exc:
        lme_run.main([*command, "--repeats", repeats])
    assert exc.value.code == 2
    assert runner.launched == []
