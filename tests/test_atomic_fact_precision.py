"""Fact validity retains microsecond precision before result limits."""

from datetime import UTC, datetime

import pytest
from sqlmodel import Session, SQLModel, create_engine

from lantai.models.tables import FactAtomic
from lantai.retrieval import wanbi_retriever
from lantai.retrieval.wanbi_retriever import search_atomic_facts_by_query


@pytest.mark.parametrize("as_of", [None, "2026-03-01T08:00:00.100000+08:00"])
@pytest.mark.parametrize(
    ("bound", "rejected_time", "accepted_time"),
    [
        ("valid_from", "2026-03-01T00:00:00.100001Z", "2026-03-01T00:00:00.100000Z"),
        ("valid_to", "2026-03-01T00:00:00.100000Z", "2026-03-01T00:00:00.100001Z"),
    ],
)
def test_fact_validity_checks_exact_boundaries_before_limit(
    monkeypatch, as_of, bound, rejected_time, accepted_time
):
    monkeypatch.setattr(
        wanbi_retriever, "utcnow", lambda: datetime(2026, 3, 1, microsecond=100000, tzinfo=UTC)
    )
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(
                FactAtomic(
                    id="outside-view",
                    statement="fractionproof outside",
                    predicate="describes",
                    **{bound: rejected_time},
                )
            )
            session.add(
                FactAtomic(
                    id="inside-view",
                    statement="fractionproof inside",
                    predicate="describes",
                    **{bound: accepted_time},
                )
            )
            session.commit()

            facts = search_atomic_facts_by_query(session, "fractionproof", limit=1, as_of=as_of)

            assert [fact["id"] for fact in facts] == ["inside-view"]
    finally:
        engine.dispose()
