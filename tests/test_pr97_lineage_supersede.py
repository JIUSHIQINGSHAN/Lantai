"""PR #97 血统最小切片：真实 SQLite 记账与读侧投影。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.api.routes_zhiming import (
    LifecycleTransitionRequest,
    lifecycle_transition_endpoint,
)
from lantai.cognition.late_correction import apply_supersede_correction
from lantai.core.acl import Principal
from lantai.models.tables import ConflictEvent, MemoryItem
from lantai.retrieval.supersede import _apply_supersede_guard
from lantai.services.record_ops_service import correct_memory, retract_memory
from lantai.services.zhiming_service import zhiming_transition_service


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


@pytest.mark.parametrize("entry", ["rest", "mcp"])
def test_online_lifecycle_supersede_records_lineage_and_projects_review_marker(param_env, entry):
    session_factory, _ = param_env
    now = datetime.now(UTC)
    with session_factory() as session:
        old = _memory("online-old", "线上旧前提", user_id="owner")
        new = _memory("online-new", "线上新前提", user_id="owner", event_time=now)
        derived = _memory(
            "online-derived", "依赖旧前提的结论", user_id="owner", source_ids=[old.id]
        )
        old_id, new_id = old.id, new.id
        session.add_all([old, new, derived])
        session.commit()

    if entry == "rest":
        result = lifecycle_transition_endpoint(
            LifecycleTransitionRequest(
                memory_id=old_id,
                target_phase="superseded",
                superseded_by=new_id,
                reason="线上迟到更正",
                apply=True,
            ),
            ctx=Principal(user_id="owner"),
        )
    else:
        from lantai.cli.mcp import handle_zhiming_lifecycle

        result = handle_zhiming_lifecycle(
            {
                "action": "transition",
                "memory_id": old_id,
                "target_phase": "superseded",
                "superseded_by": new_id,
                "reason": "线上迟到更正",
                "apply": True,
                "user_id": "owner",
            }
        )
    assert result["applied"] is True
    assert result["superseded_by"] == new_id

    with session_factory() as session:
        derived = session.get(MemoryItem, "online-derived")
        events = session.exec(
            select(ConflictEvent).where(
                ConflictEvent.memory_id == derived.id,
                ConflictEvent.kind == "premise_corrected",
            )
        ).all()
        assert len(events) == 1
        assert events[0].status == "open"
        assert events[0].detail["review_required"] is True
        result = {
            "id": derived.id,
            "score": 0.8,
            "memory": {"id": derived.id, "content": derived.content},
        }
        projected = _apply_supersede_guard([result], "现在怎么办？", session=session)
        assert projected[0]["memory"]["content"] == "[前提已更正，待复核] 依赖旧前提的结论"


def test_online_supersede_rejects_foreign_successor_without_changing_either_memory():
    engine = _engine()
    try:
        with Session(engine) as session:
            old = _memory("owned-old", "我的旧值", user_id="owner")
            foreign = _memory("foreign-new", "他人的新值", user_id="other")
            session.add_all([old, foreign])
            session.commit()

            with pytest.raises(PermissionError, match="superseding memory"):
                zhiming_transition_service(
                    memory_id=old.id,
                    target_phase="superseded",
                    superseded_by=foreign.id,
                    apply=True,
                    session=session,
                    principal=Principal(user_id="owner"),
                )

            session.expire_all()
            assert session.get(MemoryItem, old.id).lifecycle_status == "active"
            assert session.get(MemoryItem, foreign.id).lifecycle_status == "active"
            assert not session.exec(
                select(ConflictEvent).where(ConflictEvent.kind == "premise_corrected")
            ).all()
    finally:
        engine.dispose()


def test_retract_and_in_place_correction_keep_distinct_safety_boundaries(param_env):
    session_factory, _ = param_env
    with session_factory() as session:
        withdrawn = _memory("withdrawn", "自始错误的记忆", user_id="owner")
        editable = _memory("editable", "有笔误的记忆", user_id="owner")
        session.add_all([withdrawn, editable])
        session.commit()

        result = retract_memory(withdrawn.id, reason="自始错误", session=session)
        assert result["ok"] is True
        assert (
            correct_memory(withdrawn.id, new_content="不能复活改写", session=session)["error"]
            == "retracted memory cannot be corrected"
        )
        corrected = correct_memory(editable.id, new_content="笔误已修正", session=session)
        assert corrected["ok"] is True
        assert session.get(MemoryItem, withdrawn.id).status == "retracted"
        assert session.get(MemoryItem, editable.id).content == "笔误已修正"
        assert not session.exec(
            select(ConflictEvent).where(
                ConflictEvent.kind == "override",
                ConflictEvent.detail["correction_type"].as_string() == "supersede",
            )
        ).all()
