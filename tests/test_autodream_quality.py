"""离线合成集的质量指标与隔离边界，不 mock 聚类/判定/规划。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lantai.evolution.autodream import plan_distillation
from tests.test_autodream import _fixed_mem


def test_confidence_and_cohesion_are_separate():
    plan = plan_distillation([_fixed_mem("a", "咖啡 牛奶"), _fixed_mem("b", "咖啡 糖果")])
    assert plan["confidence"] == 0.65
    assert plan["cohesion"] == pytest.approx(1 / 3, abs=0.0001)


def test_offline_quality_is_reproducible_and_keeps_true_clusters(monkeypatch):
    from lantai.eval.autodream_quality import run_quality_evaluation
    from lantai.storage import db

    def forbidden():
        raise AssertionError("评测不得打开默认数据库")

    monkeypatch.setattr(db, "get_session", forbidden)
    first = run_quality_evaluation()
    assert run_quality_evaluation() == first
    assert first["sample_count"] >= 30
    baseline, current = first["baseline"], first["current"]
    assert baseline["bad_merge_rate"] > current["bad_merge_rate"]
    assert baseline["conflict_leak_rate"] > 0
    assert current["conflict_leak_rate"] == 0
    assert current["recall_of_true_clusters"] == 1
    assert current["recall_of_true_clusters"] >= baseline["recall_of_true_clusters"]
    assert current["pending_count"] > 0
    assert all(p["status"] == "pending" for p in current["proposals"])
    assert all(p["user_id"] == "synthetic" for p in current["proposals"])
    assert all(p["applied_at"] is None for p in current["proposals"])
    assert all("cohesion" in c and "confidence" in c for c in current["clusters"])
    assert all("content" not in c for c in current["clusters"])
    assert all("content" not in p for p in current["proposals"])


def test_offline_snapshot_matches_checked_in_baseline():
    from lantai.eval.autodream_quality import run_quality_evaluation

    path = Path(__file__).resolve().parents[1] / "docs/benchmarks/autodream_quality_baseline.json"
    assert run_quality_evaluation() == json.loads(path.read_text(encoding="utf-8-sig"))


def test_quality_labels_measure_exact_clusters_not_supersets():
    from lantai.eval.autodream_quality import QualityCase, run_quality_evaluation

    report = run_quality_evaluation(
        (QualityCase("bridge", ("咖啡", "咖啡 牛奶", "牛奶"), ((0, 1), (2,))),)
    )
    assert report["baseline"]["bad_merge_rate"] == 1
    assert report["baseline"]["recall_of_true_clusters"] == 0
    assert report["current"]["bad_merge_rate"] == 0
    assert report["current"]["recall_of_true_clusters"] == 1


def test_unknown_conflict_grammar_is_not_claimed_as_zero_leak():
    from lantai.eval.autodream_quality import QualityCase, run_quality_evaluation

    report = run_quality_evaluation(
        (QualityCase("unknown", ("张三职业是医生", "张三职业是教师"), ((0, 1),), ((0, 1),)),)
    )
    assert report["current"]["conflict_leak_rate"] == 1
    assert report["current"]["true_cluster_count"] == 0
    assert report["current"]["recall_of_true_clusters"] == 0


def test_offline_cli_never_connects_default_database(tmp_path):
    env = os.environ.copy()
    default_db = tmp_path / "must-not-be-created.db"
    env["DATABASE_URL"] = f"sqlite:///{default_db.as_posix()}"
    env["LANTAI_HOME"] = str(tmp_path)
    env["PYTHONIOENCODING"] = "utf-8"
    process = subprocess.run(
        [sys.executable, "-m", "lantai.eval.autodream_quality"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout)["current"]["conflict_leak_rate"] == 0
    assert not default_db.exists()
