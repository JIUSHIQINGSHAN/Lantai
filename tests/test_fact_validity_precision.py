"""原子事实有效期在真实 SQLite 上保留微秒、UTC 与半开区间。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from lantai.core.time import iso_utc, parse_iso_utc
from lantai.models.tables import FactAtomic, MemoryItem
from lantai.retrieval.wanbi_retriever import (
    fact_validity_clause,
    search_atomic_facts_by_query,
)

AS_OF = datetime(2026, 1, 1, 0, 0, 0, 100000, tzinfo=UTC)
OFFSETS = [-800000, -1, 0, 1, 800000]


def _add_pair(session, owner, bound, value):
    source_attrs = {}
    fact_attrs = {}
    if owner == "source":
        source_attrs[bound] = parse_iso_utc(value)
    else:
        fact_attrs[bound] = value
    session.add_all(
        [
            MemoryItem(id="target-source", content="target source", **source_attrs),
            MemoryItem(id="control-source", content="control source"),
            FactAtomic(
                id="target",
                statement="precisionprobe target",
                predicate="precisionprobe",
                confidence=0.9,
                source_memory_id="target-source",
                **fact_attrs,
            ),
            FactAtomic(
                id="control",
                statement="precisionprobe control",
                predicate="precisionprobe",
                confidence=0.9,
                source_memory_id="control-source",
            ),
        ]
    )
    session.commit()


def _selected(session, as_of):
    return set(
        session.exec(
            select(FactAtomic.id)
            .outerjoin(MemoryItem, FactAtomic.source_memory_id == MemoryItem.id)
            .where(fact_validity_clause(as_of, include_source=True))
        ).all()
    )


@pytest.mark.parametrize("owner", ["fact", "source"])
@pytest.mark.parametrize("bound", ["valid_from", "valid_to"])
@pytest.mark.parametrize("offset", OFFSETS)
def test_fact_validity_keeps_microsecond_half_open_boundary(param_env, owner, bound, offset):
    sf, _ = param_env
    with sf() as session:
        _add_pair(session, owner, bound, iso_utc(AS_OF + timedelta(microseconds=offset)))
        selected = _selected(session, AS_OF)
    assert "control" in selected
    assert ("target" in selected) == (offset <= 0 if bound == "valid_from" else offset > 0)


@pytest.mark.parametrize("owner", ["fact", "source"])
@pytest.mark.parametrize("bound", ["valid_from", "valid_to"])
@pytest.mark.parametrize(
    ("as_of", "value"),
    [
        (AS_OF, "2026-01-01T08:00:00.100001+08:00"),
        (AS_OF, "2025-12-31T19:00:00.100001-05:00"),
        (AS_OF + timedelta(microseconds=1), "2026-01-01T08:00:00.1+08:00"),
        (AS_OF + timedelta(microseconds=1), "2026-01-01T00:00:00.100Z"),
        (AS_OF.replace(microsecond=1), "2026-01-01T08:00:00+08:00"),
        (AS_OF, "2026-01-01 00:00:00.100001"),
        (AS_OF.replace(microsecond=999998), "2026-01-01T00:00:00.999999+00:00"),
        (AS_OF.replace(second=1, microsecond=0), "2026-01-01T00:00:00.999999+00:00"),
        (AS_OF.replace(microsecond=0), "2025-12-31T19:59:59.999999-04:00"),
        (AS_OF, "2026-01-01T08:00:00.100000+08:00"),
    ],
    ids=[
        "positive-offset",
        "negative-offset",
        "one-fraction-digit",
        "three-fraction-digits-z",
        "no-fraction",
        "naive-utc",
        "last-microsecond",
        "next-second",
        "date-crossing-offset",
        "equal-offset",
    ],
)
def test_fact_validity_normalizes_zone_without_rounding(param_env, owner, bound, as_of, value):
    sf, _ = param_env
    with sf() as session:
        _add_pair(session, owner, bound, value)
        selected = _selected(session, as_of)
    normalized = parse_iso_utc(value)
    expected = normalized <= as_of if bound == "valid_from" else normalized > as_of
    assert "control" in selected
    assert ("target" in selected) == expected


@pytest.mark.parametrize("bound", ["valid_from", "valid_to"])
@pytest.mark.parametrize("offset", OFFSETS)
def test_atomic_fact_search_preserves_subsecond_validity(param_env, bound, offset):
    sf, _ = param_env
    with sf() as session:
        _add_pair(session, "fact", bound, iso_utc(AS_OF + timedelta(microseconds=offset)))
        selected = {
            fact["id"]
            for fact in search_atomic_facts_by_query(session, "precisionprobe", as_of=AS_OF)
        }
    assert "control" in selected
    assert ("target" in selected) == (offset <= 0 if bound == "valid_from" else offset > 0)


@pytest.mark.parametrize("owner", ["fact", "source"])
@pytest.mark.parametrize("bound", ["valid_from", "valid_to"])
@pytest.mark.parametrize("offset", OFFSETS)
def test_graph_fact_and_source_preserve_subsecond_validity(
    param_env, monkeypatch, owner, bound, offset
):
    from lantai.retrieval import graph_retriever

    sf, _ = param_env
    monkeypatch.setattr(graph_retriever, "utcnow", lambda: AS_OF)
    with sf() as session:
        _add_pair(session, owner, bound, iso_utc(AS_OF + timedelta(microseconds=offset)))
        selected = {
            item["content"]
            for item in graph_retriever.expand_graph_associations(
                ["target-source", "control-source"], session=session
            )
        }
    assert "precisionprobe control" in selected
    assert ("precisionprobe target" in selected) == (
        offset <= 0 if bound == "valid_from" else offset > 0
    )
