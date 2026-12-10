"""Read-only marker scans for explicitly supplied, synthetic SQLite databases.

The report locates copies; it is never a deletion selector or a promise to erase
backups, host contexts, or content without an identifier-bound relationship.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from sqlalchemy import JSON, String, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.types import NullType


def _contains(value: object, marker: str) -> bool:
    if isinstance(value, dict):
        return any(_contains(key, marker) or _contains(item, marker) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains(item, marker) for item in value)
    if not isinstance(value, str):
        return False
    if marker in value:
        return True
    # JSON escapes can hide a Unicode marker from raw substring matching.
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return False
    if isinstance(decoded, str):
        return marker in decoded
    return _contains(decoded, marker)


def scan_residue(engine: Engine, markers: Iterable[str]) -> list[dict]:
    """Count rows containing each unique marker in every persisted text column.

    Callers must supply their synthetic database explicitly. JSON containers and
    SQLite FTS columns are included; reports contain only markers and counts,
    never the scanned text. No write statements or persistent settings are used.
    """
    if isinstance(markers, (str, bytes)):
        raise ValueError("markers must be a nonempty iterable of unique nonempty strings")
    markers = list(markers)
    if (
        not markers
        or any(not isinstance(marker, str) or not marker for marker in markers)
        or len(set(markers)) != len(markers)
    ):
        raise ValueError("markers must be a nonempty iterable of unique nonempty strings")
    if engine.dialect.name != "sqlite":
        raise ValueError("the residue scanner requires a synthetic SQLite database")

    hits = []
    with engine.connect() as connection:
        inspector = inspect(connection)
        quote = connection.dialect.identifier_preparer.quote_identifier
        for table in sorted(inspector.get_table_names()):
            for column in sorted(inspector.get_columns(table), key=lambda item: item["name"]):
                # Virtual FTS tables expose untyped columns through reflection.
                if not isinstance(column["type"], (String, JSON, NullType)):
                    continue
                name = column["name"]
                rows = connection.exec_driver_sql(
                    f"SELECT {quote(name)} FROM {quote(table)} WHERE typeof({quote(name)}) = 'text'"
                )
                counts = dict.fromkeys(markers, 0)
                for (value,) in rows:
                    for marker in markers:
                        counts[marker] += int(_contains(value, marker))
                hits.extend(
                    {"marker": marker, "table": table, "column": name, "count": count}
                    for marker, count in sorted(counts.items())
                    if count
                )
    return sorted(hits, key=lambda hit: (hit["marker"], hit["table"], hit["column"]))
