"""Real service worlds, process isolation and offline L1 reporting."""

from copy import deepcopy
from pathlib import Path

from lantai.eval.paired import grade_evidence, run_paired_eval, run_world
from lantai.eval.paired_cases import build_pair_cases


def test_real_service_pairs_and_naive_controls():
    report = run_paired_eval()
    assert report["metrics"]["total_pairs"] == 5
    assert report["metrics"]["valid_pairs"] == 5, report["pairs"]
    assert report["metrics"]["missing_worlds"] == 0
    assert set(report["by_change_type"]) == {"correct", "retract", "supersede", "value_swap"}
    worlds = [r[s] for r in report["pairs"] for s in ("a", "b")]
    assert len({w["isolation"]["pid"] for w in worlds}) == 10
    assert len({w["isolation"]["data_root"] for w in worlds}) == 10
    assert all(w["isolation"]["initial_memory_count"] == 0 for w in worlds)
    assert all(w["isolation"]["network_attempts"] == 0 for w in worlds)
    assert all(not w["warnings"] for w in worlds)
    assert all(not Path(w["isolation"]["data_root"]).exists() for w in worlds)
    assert set(report["controls"]) == {"default_frame", "latest_record", "most_important"}
    for control in report["controls"].values():
        assert control["pair_acc"] < 1
        assert control["valid_pairs"] == 5
    assert report["controls"]["default_frame"]["same_frame_rate"] == 1
    # These assertions check state construction even when retrieval has a miss.
    corrected = next(r for r in report["pairs"] if r["id"] == "correct-current")
    assert corrected["b"]["operations"][-1]["version"] == 2
    retracted = next(r for r in report["pairs"] if r["id"] == "retract-current")
    assert retracted["b"]["evidence"] == ["青禾项目的编辑器是 VSCode。"]
    assert retracted["b"]["correct"] is True


def test_declared_current_and_historical_evidence_are_graded_independently():
    cases = build_pair_cases()
    current, history = cases[2], cases[4]
    assert grade_evidence(current, "b", current["expect_b"])
    assert not grade_evidence(current, "b", current["expect_a"])
    assert grade_evidence(history, "b", history["expect_b"])
    assert not grade_evidence(history, "b", history["expect_a"])
    assert not grade_evidence(current, "a", [])
    assert grade_evidence(cases[1], "b", [])
    assert not grade_evidence(cases[1], "b", cases[1]["expect_a"])


def test_most_important_control_uses_real_feedback_weights():
    world = run_world(build_pair_cases()[0], "a")
    assert world["controls"]["most_important"] == ["青禾项目的编辑器是 VSCode。"]
    assert world["operations"][-1] == {"kind": "feedback", "ok": True, "importance": 0.7}


def test_service_failure_is_missing_and_next_world_starts_clean():
    case = deepcopy(build_pair_cases()[0])
    case["b"]["ops"] = [{"kind": "correct", "ref": "target", "content": ""}]
    report = run_paired_eval([case])
    assert report["metrics"]["missing_pairs"] == 1
    assert report["metrics"]["missing_worlds"] == 1
    assert report["metrics"]["pair_coverage"] == 0
    assert report["metrics"]["world_coverage"] == 0.5
    assert report["metrics"]["pair_acc"] is None
    assert "content is required" in report["pairs"][0]["b"]["error"]
    clean = run_world(build_pair_cases()[0], "b")
    assert clean["isolation"]["initial_memory_count"] == 0
    assert clean["operations"][-1]["version"] == 2


def test_successful_empty_frame_is_valid_but_timeout_is_missing():
    case = deepcopy(build_pair_cases()[1])
    for side in ("a", "b"):
        case[side]["seeds"] = case[side]["seeds"][:1]
    report = run_paired_eval([case])
    assert report["pairs"][0]["b"]["evidence"] == []
    assert report["metrics"]["valid_pairs"] == 1
    assert report["metrics"]["pair_acc"] == 1
    timed_out = run_world(case, "a", timeout=0.001)
    assert timed_out["evidence"] is None
    assert "TimeoutExpired" in timed_out["error"]


def test_initially_empty_worlds_are_valid_for_all_controls():
    case = deepcopy(build_pair_cases()[1])
    for side in ("a", "b"):
        case[side] = {"seeds": [], "ops": []}
        case[f"expect_{side}"] = []
    report = run_paired_eval([case])
    assert report["metrics"]["valid_pairs"] == 1, report["pairs"]
    assert report["metrics"]["pair_acc"] == 1
    for name in ("latest_record", "most_important"):
        assert report["controls"][name]["pair_acc"] == 1


def test_isolated_settings_ignore_file_configuration(tmp_path):
    from pydantic_settings import BaseSettings, SettingsConfigDict

    from lantai.eval.paired_world import isolated_settings_source

    config = tmp_path / ".env"
    config.write_text("RETRIEVAL_LIMIT=99\n", encoding="utf-8")

    class SyntheticSettings(BaseSettings):
        model_config = SettingsConfigDict(env_file=config)
        RETRIEVAL_LIMIT: int = 5

    assert SyntheticSettings().RETRIEVAL_LIMIT == 99
    with isolated_settings_source():
        assert SyntheticSettings().RETRIEVAL_LIMIT == 5
    assert SyntheticSettings().RETRIEVAL_LIMIT == 99


def test_reversed_world_order_preserves_evidence_and_restores_parent_state():
    import os

    from lantai.core.settings import settings
    from lantai.storage import db

    saved_env, saved_engine, saved_home = dict(os.environ), db.engine, settings.LANTAI_HOME
    case = build_pair_cases()[2]
    b_first, a_second = run_world(case, "b"), run_world(case, "a")
    a_first, b_second = run_world(case, "a"), run_world(case, "b")
    from lantai.eval.paired_metrics import normalize_frame

    assert normalize_frame(a_first["evidence"]) == normalize_frame(a_second["evidence"])
    assert normalize_frame(b_first["evidence"]) == normalize_frame(b_second["evidence"])
    assert grade_evidence(case, "a", a_first["evidence"])
    assert grade_evidence(case, "b", b_first["evidence"])
    assert dict(os.environ) == saved_env
    assert db.engine is saved_engine
    assert saved_home == settings.LANTAI_HOME
