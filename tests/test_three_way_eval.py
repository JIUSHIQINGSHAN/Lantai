"""Real retrieval smoke; only the external answer model is supplied locally."""

import pytest

from lantai.eval.three_way import grade_answer, run_three_way_eval


def test_offline_reader_answers_current_question_only():
    from lantai.eval.three_way import offline_answer

    evidence = ["青禾项目的代号是紫藤。", "青禾会议安排在15:40。"]
    assert offline_answer("青禾会议安排在几点？", evidence) == "15:40"
    assert offline_answer("青禾打印机的型号是什么？", evidence) == "未知"


def test_answer_judge_counts_wrong_assertions_separately_from_abstention():
    case = {"expected": ["紫藤"], "forbidden": ["白桦"], "unknown": False}
    assert grade_answer(case, "紫藤") == {"correct": True, "misleading": False, "abstained": False}
    assert grade_answer(case, "白桦") == {"correct": False, "misleading": True, "abstained": False}
    assert grade_answer(case, "未知") == {"correct": False, "misleading": False, "abstained": True}
    assert not grade_answer(case, "紫藤，另一个名字是白桦")["correct"]


def test_three_way_executes_same_questions_with_real_storage_and_retrieval(tmp_path):
    def synthetic_answer(question, evidence):
        return "紫藤" if any("紫藤" in text for text in evidence) else "未知"

    result = run_three_way_eval(tmp_path, synthetic_answer, limit=1)
    assert result["case_count"] == 1
    assert set(result["metrics"]) == {"no_memory", "simple_fts", "lantai"}
    assert len(result["observations"]) == 3
    assert {row["query"] for row in result["observations"]} == {"青禾项目的代号是什么？"}
    assert result["metrics"]["no_memory"]["correct"] == 0
    assert result["metrics"]["simple_fts"]["correct"] == 1
    assert result["metrics"]["lantai"]["correct"] == 1
    assert all(row["error"] is None for row in result["observations"])


def test_three_way_repeats_keep_case_denominator_and_report_run_variance(tmp_path):
    def synthetic_answer(_question, evidence):
        return "紫藤" if any("紫藤" in text for text in evidence) else "未知"

    result = run_three_way_eval(tmp_path, synthetic_answer, limit=1, repeats=3)
    assert result["configuration"]["repeats"] == 3
    assert len(result["repeat_runs"]) == 3
    assert len(result["observations"]) == 9
    assert all(result["metrics"][arm]["total"] == 1 for arm in result["metrics"])
    for summary in result["repeat_summary"]["by_arm"].values():
        assert summary["n"] == 3
        assert summary["variance"] == 0
        assert summary["ci95"] is not None
    assert result["metrics"]["no_memory"]["low_power"] is True


def test_three_way_refuses_invalid_repeat_count(tmp_path):
    with pytest.raises(ValueError, match="repeats"):
        run_three_way_eval(tmp_path, lambda *_args: "未知", limit=1, repeats=0)


def test_evaluation_refuses_existing_data_before_opening_storage(tmp_path):
    marker = tmp_path / "existing.txt"
    marker.write_text("synthetic protected data", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        run_three_way_eval(tmp_path, lambda *_args: "未知", limit=1)
    assert marker.read_text(encoding="utf-8") == "synthetic protected data"
    assert list(tmp_path.iterdir()) == [marker]
