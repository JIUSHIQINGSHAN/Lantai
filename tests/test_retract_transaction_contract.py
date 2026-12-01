"""Real SQLite failures must roll back retraction and permit the same-session retry."""

import pytest
from sqlalchemy import text
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.models.tables import FactAtomic, FactEntity, MemoryAuditEvent, MemoryItem
from lantai.services import record_ops_service as ops
from lantai.storage.fts import fts_has_row, init_fts, sync_fts


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'retract.sqlite'}")
    SQLModel.metadata.create_all(engine)
    raw = engine.raw_connection()
    try:
        assert init_fts(raw)
    finally:
        raw.close()
    with Session(engine) as session:
        session.add(MemoryItem(id="source", key="source", content="quasar source"))
        for suffix in ("a", "b"):
            session.add(
                FactAtomic(
                    id=f"fact-{suffix}",
                    source_memory_id="source",
                    statement=f"quasar fact {suffix}",
                    predicate="derive",
                    confidence=0.9,
                )
            )
            session.add(FactEntity(fact_id=f"fact-{suffix}", entity_name=suffix, role="subject"))
        sync_fts(session, "source", "quasar source")
        session.commit()
    yield engine
    engine.dispose()


def _assert_retracted(engine):
    with Session(engine) as observer:
        assert observer.get(MemoryItem, "source").status == "retracted"
        facts = observer.exec(select(FactAtomic)).all()
        assert len(facts) == 2
        assert all(fact.confidence == 0.0 and fact.valid_to for fact in facts)
        assert observer.exec(select(FactEntity)).all() == []
        assert not fts_has_row(observer, "source")


@pytest.mark.parametrize(
    ("table", "operation"),
    [
        ("fact_atomic", "UPDATE"),
        ("fact_entity", "DELETE"),
        ("memory_audit_events", "INSERT"),
        ("memoryitem", "UPDATE"),
    ],
)
def test_retract_sql_failure_rolls_back_every_surface_and_retries(
    engine, monkeypatch, table, operation
):
    vector_calls = []

    def delete_vector(memory_id):
        _assert_retracted(engine)
        vector_calls.append(memory_id)
        return True

    monkeypatch.setattr(ops, "sync_vector_delete", delete_vector)
    with engine.begin() as conn:
        conn.execute(
            text(
                f"CREATE TRIGGER reject_retract BEFORE {operation} ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'synthetic SQL failure'); END"
            )
        )
    with Session(engine) as session:
        result = ops.retract_memory("source", reason="correction", session=session)
        assert result["ok"] is False
        assert result["retryable"] is True
        assert vector_calls == []
        # This same session must be usable after the service handles the failure.
        assert session.get(MemoryItem, "source").status == "active"
        with Session(engine) as observer:
            assert observer.get(MemoryItem, "source").status == "active"
            assert fts_has_row(observer, "source")
            assert len(observer.exec(select(FactEntity)).all()) == 2
            assert all(
                fact.confidence == 0.9 and fact.valid_to is None
                for fact in observer.exec(select(FactAtomic)).all()
            )
            assert observer.exec(select(MemoryAuditEvent)).all() == []
        with engine.begin() as conn:
            conn.execute(text("DROP TRIGGER reject_retract"))
        result = ops.retract_memory("source", reason="correction", session=session)
        assert result["ok"] is True
        assert vector_calls == ["source"]
    _assert_retracted(engine)
    with Session(engine) as observer:
        assert len(observer.exec(select(MemoryAuditEvent)).all()) == 3


def test_retract_reentry_repairs_legacy_residue_without_duplicate_audit(engine, monkeypatch):
    with Session(engine) as session:
        session.get(MemoryItem, "source").status = "retracted"
        # An older partial cascade may have zeroed confidence but left projections.
        session.get(FactAtomic, "fact-a").confidence = 0.0
        session.commit()
    vector_calls = []

    def delete_vector(memory_id):
        _assert_retracted(engine)
        vector_calls.append(memory_id)
        return True

    monkeypatch.setattr(ops, "sync_vector_delete", delete_vector)
    with Session(engine) as session:
        first = ops.retract_memory("source", reason="repair", session=session)
        assert first["ok"] and first["already_retracted"]
        _assert_retracted(engine)
        audit_count = len(session.exec(select(MemoryAuditEvent)).all())
        assert audit_count == 2
        second = ops.retract_memory("source", reason="repair", session=session)
        assert second["ok"] and second["already_retracted"]
        assert len(session.exec(select(MemoryAuditEvent)).all()) == audit_count
    assert vector_calls == ["source", "source"]


def test_retract_vector_failure_is_visible_and_reentry_can_retry(engine, monkeypatch):
    def failed_delete(_memory_id):
        _assert_retracted(engine)
        return False

    monkeypatch.setattr(ops, "sync_vector_delete", failed_delete)
    with Session(engine) as session:
        first = ops.retract_memory("source", reason="correction", session=session)
        assert first["ok"] and first["vector_removed"] is False and first["warnings"]
        audit_count = len(session.exec(select(MemoryAuditEvent)).all())
        monkeypatch.setattr(ops, "sync_vector_delete", lambda _memory_id: True)
        second = ops.retract_memory("source", reason="retry", session=session)
        assert second["ok"] and second["already_retracted"]
        assert second["vector_removed"] is True
        assert len(session.exec(select(MemoryAuditEvent)).all()) == audit_count
