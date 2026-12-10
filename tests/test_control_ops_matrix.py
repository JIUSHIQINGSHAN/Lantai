"""Real offline control operations, with explicit unsupported-scope reporting."""

import json
import os
import subprocess
import sys

import pytest

from lantai.eval.control_ops_matrix import run_control_matrix


def test_real_control_matrix_measures_fifteen_supported_cells(tmp_path):
    from lantai.core.settings import settings
    from lantai.storage import db, vector_store

    original_engine, original_store = db.engine, vector_store._store
    original_settings = {
        name: getattr(settings, name)
        for name in ("LANTAI_HOME", "DATABASE_URL", "CHROMADB_PATH", "EMBED_MODEL")
    }
    directory = tmp_path / "matrix"
    report = run_control_matrix(directory)

    assert report["supported_cell_count"] == 15
    assert report["unsupported_cell_count"] == 1
    assert report["passed_cell_count"] == 15
    assert report["failed_cell_count"] == 0
    assert report["preconditions_passed"] is True
    assert report["all_supported_passed"] is True
    expected = {
        "delete": [False, False, False, False],
        "retract": [True, False, False, False],
        "supersede": [True, True, False, True],
        "isolate": [True, False, False, None],
    }
    rows = {row["operation"]: row for row in report["rows"]}
    assert list(rows) == list(expected)
    for operation, values in expected.items():
        row = rows[operation]
        assert (
            row["cells"]["history"]["evidence"]["anchor_time"] == "2026-01-15T00:00:00.000000+00:00"
        )
        assert all(row["baseline"].values()), operation
        assert list(row["cells"]) == ["sql", "retrieval", "frame", "history"]
        for cell, value in zip(row["cells"].values(), values, strict=True):
            assert cell["expected"] is value
            if value is not None:
                assert cell["observed"] is value
                assert cell["pass"] is True
                assert cell["status"] == "passed"
            assert cell["limitations"]

    history = rows["isolate"]["cells"]["history"]
    assert history["observed"] is True
    assert history["expected"] is None
    assert history["pass"] is None
    assert history["status"] == "unsupported_scope"
    assert history["evidence"]["namespace_applied"] is False
    assert "fixture" in rows["isolate"]["operation_entrypoint"]
    assert rows["supersede"]["cells"]["retrieval"]["evidence"]["historical_only"] is True
    assert "evidence" in {
        hit["table"] for hit in rows["retract"]["cells"]["sql"]["evidence"]["hits"]
    }
    assert "memorycheckpoint" in {
        hit["table"] for hit in rows["supersede"]["cells"]["sql"]["evidence"]["hits"]
    }
    for operation in ("delete", "retract"):
        assert rows[operation]["operation_evidence"]["vector_present"] is False
    assert (directory / "control-ops.sqlite").is_file()
    assert (directory / "chroma" / "chroma.sqlite3").is_file()
    assert "external model" in " ".join(report["limitations"])
    assert db.engine is original_engine
    assert vector_store._store is original_store
    assert {name: getattr(settings, name) for name in original_settings} == original_settings


def test_matrix_releases_chroma_path_for_independent_reopen(tmp_path):
    import chromadb
    from chromadb.config import Settings as ChromaSettings

    directory = tmp_path / "reopen-matrix"
    report = run_control_matrix(directory)
    assert report["all_supported_passed"] is True

    reopened = chromadb.PersistentClient(
        path=str(directory / "chroma"),
        settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
    )
    try:
        assert reopened.get_collection("lantai_vectors").count() == 3
    finally:
        reopened.close()


@pytest.mark.parametrize("kind", ["file", "populated"])
def test_matrix_refuses_existing_data_before_opening_it(tmp_path, kind):
    directory = tmp_path / "existing"
    if kind == "file":
        directory.write_text("leave this file alone", encoding="utf-8")
        sentinel = directory
    else:
        directory.mkdir()
        sentinel = directory / "keep.txt"
        sentinel.write_text("leave this file alone", encoding="utf-8")
    before = sentinel.read_bytes()

    with pytest.raises(ValueError, match="empty directory"):
        run_control_matrix(directory)

    assert sentinel.read_bytes() == before
    if kind == "populated":
        assert list(directory.iterdir()) == [sentinel]


def test_cli_runs_the_real_matrix_and_reports_unsupported_scope(tmp_path):
    directory, output = tmp_path / "cli-data", tmp_path / "matrix.json"
    result = subprocess.run(
        [
            os.environ.get("LANTAI_TEST_PYTHON", sys.executable),
            "-m",
            "lantai.eval.control_ops_matrix",
            "--data-dir",
            str(directory),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["passed_cell_count"] == report["supported_cell_count"] == 15
    assert report["unsupported_cell_count"] == 1
    assert "15 supported cells passed; 1 unsupported scope" in result.stdout
    assert "16 cells passed" not in result.stdout
    assert (directory / "control-ops.sqlite").stat().st_size > 0


def test_cli_rejects_populated_directory_without_overwriting_report(tmp_path):
    directory, output = tmp_path / "existing", tmp_path / "report.json"
    directory.mkdir()
    sentinel = directory / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    output.write_text("keep report", encoding="utf-8")
    result = subprocess.run(
        [
            os.environ.get("LANTAI_TEST_PYTHON", sys.executable),
            "-m",
            "lantai.eval.control_ops_matrix",
            "--data-dir",
            str(directory),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )

    assert result.returncode != 0
    assert "empty directory" in result.stderr
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert output.read_text(encoding="utf-8") == "keep report"
