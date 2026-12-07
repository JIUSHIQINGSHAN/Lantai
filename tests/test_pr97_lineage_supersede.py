"""PR #97 血统最小切片：真实 SQLite 记账与读侧投影。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.cognition.late_correction import apply_supersede_correction
from lantai.models.tables import ConflictEvent, MemoryItem
from lantai.retrieval.supersede import _apply_supersede_guard


def _memory(memory_id: str, content: str, **kwargs) -> MemoryItem:
    return MemoryItem(
        id=memory_id,
        content=content,
        status="active",
        lifecycle_status="active",
        event_time_precision="",
        **kwargs,
    )


def _engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def test_supersede_records_memory_lineage_without_changing_derived_state():
    engine = _engine()
    try:
        now = datetime.now(UTC)
        with Session(engine) as session:
            old = _memory("mem-old", "会议在16:00", event_time=now - timedelta(days=2))
            new = _memory("mem-new", "会议改到15:30", event_time=now - timedelta(days=1))
            derived = _memory(
                "mem-derived",
                "应在15:15出发",
                source_ids=[old.id],
                event_time=now,
            )
            session.add_all([old, new, derived])
            session.commit()

            result = apply_supersede_correction(old, new, session=session, reason="时间更正")
            assert result["ok"] is True
            session.commit()

        with Session(engine) as session:
            derived = session.get(MemoryItem, "mem-derived")
            assert derived.status == "active"
            assert derived.lifecycle_status == "active"
            events = session.exec(
                select(ConflictEvent).where(
                    ConflictEvent.memory_id == "mem-derived",
                    ConflictEvent.kind == "premise_corrected",
                )
            ).all()
            assert len(events) == 1
            assert events[0].incoming_ref == ""
            assert events[0].detail["source_memory_id"] == "mem-old"
            assert events[0].detail["replacement_memory_id"] == "mem-new"
    finally:
        engine.dispose()


def test_mixed_non_memory_source_is_not_marked():
    engine = _engine()
    try:
        now = datetime.now(UTC)
        with Session(engine) as session:
            old = _memory("mem-old", "旧事实", event_time=now - timedelta(days=2))
            new = _memory("mem-new", "新事实", event_time=now - timedelta(days=1))
            mixed = _memory(
                "mem-mixed",
                "由旧事实和消息共同形成",
                source_ids=[old.id, "message-123"],
                event_time=now,
            )
            session.add_all([old, new, mixed])
            session.commit()

            assert apply_supersede_correction(old, new, session=session)["ok"] is True
            session.commit()

            assert not session.exec(
                select(ConflictEvent).where(
                    ConflictEvent.memory_id == mixed.id,
                    ConflictEvent.kind == "premise_corrected",
                )
            ).first()
    finally:
        engine.dispose()


def test_repeated_supersede_trigger_is_idempotent_for_lineage_ledger():
    engine = _engine()
    try:
        now = datetime.now(UTC)
        with Session(engine) as session:
            old = _memory("mem-old", "旧事实", event_time=now - timedelta(days=2))
            new = _memory("mem-new", "新事实", event_time=now - timedelta(days=1))
            derived = _memory("mem-derived", "衍生事实", source_ids=[old.id], event_time=now)
            session.add_all([old, new, derived])
            session.commit()

            assert apply_supersede_correction(old, new, session=session)["ok"] is True
            session.commit()
            session.expire_all()
            old = session.get(MemoryItem, old.id)
            new = session.get(MemoryItem, new.id)
            assert apply_supersede_correction(old, new, session=session)["ok"] is True
            session.commit()

            events = session.exec(
                select(ConflictEvent).where(
                    ConflictEvent.memory_id == derived.id,
                    ConflictEvent.kind == "premise_corrected",
                )
            ).all()
            assert len(events) == 1
    finally:
        engine.dispose()


def test_read_side_projects_premise_correction_from_ledger():
    engine = _engine()
    try:
        with Session(engine) as session:
            derived = _memory("mem-derived", "衍生事实")
            session.add(derived)
            session.add(
                ConflictEvent(
                    id="cfev-premise",
                    memory_id=derived.id,
                    kind="premise_corrected",
                    incoming_ref="",
                    detail={"source_memory_id": "mem-old", "replacement_memory_id": "mem-new"},
                    status="resolved",
                )
            )
            session.commit()

            result = {
                "id": derived.id,
                "score": 0.8,
                "memory": {
                    "id": derived.id,
                    "content": derived.content,
                    "status": "active",
                    "lifecycle_status": "active",
                },
            }
            out = _apply_supersede_guard([result], "现在怎么办？", session=session)

            assert out[0]["memory"]["content"].startswith("[前提已更正")
            assert result["memory"]["content"] == "衍生事实"
    finally:
        engine.dispose()
