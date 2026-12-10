"""Read-only residue reports over synthetic SQLite text and nested JSON."""

import json

import pytest
from sqlalchemy import JSON, Column, Integer, MetaData, Table, Text
from sqlmodel import create_engine

from lantai.eval.delete_residue import scan_residue


def test_scan_reports_rows_per_column_and_decodes_nested_json(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'synthetic-residue.db'}")
    metadata = MetaData()
    table = Table(
        "synthetic_copies",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("body", Text),
        Column("detail", JSON),
    )
    metadata.create_all(engine)
    marker = "SYNTHETIC-ONLY-UNIQUE-\u706f"
    with engine.begin() as connection:
        connection.execute(
            table.insert(),
            [
                {"id": 1, "body": marker * 2, "detail": {"nested": [{"value": marker}]}},
                {"id": 2, "body": "unrelated", "detail": {"value": "unrelated"}},
            ],
        )
    with engine.connect() as connection:
        before = connection.exec_driver_sql("SELECT * FROM synthetic_copies ORDER BY id").all()
        assert "\\u706f" in before[0][2]

    assert scan_residue(engine, [marker]) == [
        {"marker": marker, "table": "synthetic_copies", "column": "body", "count": 1},
        {"marker": marker, "table": "synthetic_copies", "column": "detail", "count": 1},
    ]
    assert scan_residue(engine, ["ABSENT-SYNTHETIC-MARKER"]) == []
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT * FROM synthetic_copies ORDER BY id").all() == (
            before
        )
        assert json.loads(before[0][2]) == {"nested": [{"value": marker}]}
    engine.dispose()


@pytest.mark.parametrize("markers", [[], [""], ["same", "same"], ["valid", 1], "scalar"])
def test_scan_rejects_ambiguous_marker_sets(markers):
    engine = create_engine("sqlite://")
    try:
        with pytest.raises(ValueError, match="markers"):
            scan_residue(engine, markers)
    finally:
        engine.dispose()


def test_scan_includes_sqlite_fts_columns_without_declared_text_types(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'synthetic-fts.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE VIRTUAL TABLE synthetic_fts USING fts5(content)")
        connection.exec_driver_sql(
            "INSERT INTO synthetic_fts(content) VALUES (?)", ("SYNTHETIC-FTS-MARKER",)
        )

    report = scan_residue(engine, ["SYNTHETIC-FTS-MARKER"])

    assert {
        "marker": "SYNTHETIC-FTS-MARKER",
        "table": "synthetic_fts",
        "column": "content",
        "count": 1,
    } in report
    engine.dispose()
