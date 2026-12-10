"""Real SQLite regressions for promotion rollback and concurrent publication."""

from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.cognition.tongpao import CrystalDraft, TongpaoEngine
from lantai.core.acl import Principal
from lantai.models.tables import (
    MemoryEdge,
    MemoryItem,
    SkillCrystal,
    SkillPromotionAudit,
    SkillShadowReport,
    SwarmKnowledgeEvent,
)


def _owner(agent_id="agent-a"):
    return Principal(
        tenant_id="tenant-atomic",
        user_id="user-atomic",
        agent_id=agent_id,
        federation_id="federation-atomic",
    )


def _ready_crystal():
    engine = TongpaoEngine(principal=_owner())
    crystal_id = engine.register_crystal(
        CrystalDraft("atomic-release", "before release", ["run tests", "inspect results"], 1, 0)
    )
    version = hashlib.sha256(b'["before release",["run tests","inspect results"]]').hexdigest()
    for number, agent in enumerate(("agent-a", "agent-b", "agent-a")):
        TongpaoEngine(principal=_owner(agent)).record_shadow_result(
            crystal_id,
            agent_id=agent,
            success=True,
            verification_hash=version,
            execution_id=f"run-{number}",
        )
    return crystal_id


class _VectorSink:
    def __init__(self):
        self.rows = {}

    def add(self, *, ids, embeddings, metadatas):
        self.rows.update(zip(ids, metadatas))

    def delete(self, ids):
        for identifier in ids:
            self.rows.pop(identifier, None)

    def has(self, identifier):
        return identifier in self.rows


@pytest.fixture()
def publication_env(tmp_path, monkeypatch):
    import lantai.retrieval.hybrid as hybrid
    import lantai.services.mem_command as commands
    import lantai.storage.db as database
    from lantai.storage.fts import init_fts

    engine = create_engine(
        f"sqlite:///{tmp_path / 'promotion.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    SQLModel.metadata.create_all(engine)
    connection = engine.raw_connection()
    try:
        assert init_fts(connection)
    finally:
        connection.close()

    def factory():
        return Session(engine)

    vectors = _VectorSink()
    monkeypatch.setattr(database, "get_session", factory)
    monkeypatch.setattr(hybrid, "get_vector_store", lambda: vectors)
    monkeypatch.setattr(commands, "embed", lambda texts: [[0.1] * 8 for _ in texts])
    yield factory, engine, vectors
    engine.dispose()


def test_failed_publication_rolls_back_skill_assessment_indexes_and_event(publication_env):
    factory, _, vectors = publication_env
    crystal_id = _ready_crystal()
    with factory() as session:
        session.exec(
            text(
                "CREATE TRIGGER reject_publication BEFORE INSERT ON swarm_knowledge_event "
                "BEGIN SELECT RAISE(ABORT, 'publication rejected'); END"
            )
        )
        session.commit()

    with pytest.raises(IntegrityError, match="publication rejected"):
        TongpaoEngine(principal=_owner()).promote_crystal(crystal_id)

    with factory() as session:
        assert session.exec(select(MemoryItem)).all() == []
        assert session.exec(select(SkillPromotionAudit)).all() == []
        assert session.exec(select(SwarmKnowledgeEvent)).all() == []
        assert session.exec(select(MemoryEdge)).all() == []
        assert session.exec(text("SELECT memory_id FROM memory_fts")).all() == []
        crystal = session.get(SkillCrystal, crystal_id)
        assert (crystal.status, crystal.shadow_state) == ("observing", "observing")
    assert vectors.rows == {}


def test_parallel_shadow_reports_preserve_every_receipt_and_count(publication_env):
    factory, engine, _ = publication_env
    owner = TongpaoEngine(principal=_owner())
    crystal_id = owner.register_crystal(
        CrystalDraft("parallel-reports", "before release", ["run tests", "inspect results"], 1, 0)
    )
    version = owner.evaluate_crystal(crystal_id)["verification_hash"]
    first_read = threading.Event()
    second_finished = threading.Event()
    results, errors = [], []

    def pause_first_read(connection, cursor, statement, parameters, context, executemany):
        if (
            threading.current_thread().name == "first-report"
            and statement.startswith("SELECT skillcrystal.")
            and not first_read.is_set()
        ):
            first_read.set()
            second_finished.wait(0.25)

    event.listen(engine, "after_cursor_execute", pause_first_read)

    def report(agent, execution_id):
        try:
            results.append(
                TongpaoEngine(principal=_owner(agent)).record_shadow_result(
                    crystal_id,
                    agent_id=agent,
                    success=True,
                    verification_hash=version,
                    execution_id=execution_id,
                )
            )
        except Exception as error:
            errors.append(error)
        finally:
            if agent == "agent-b":
                second_finished.set()

    first = threading.Thread(target=report, args=("agent-a", "first-run"), name="first-report")
    second = threading.Thread(target=report, args=("agent-b", "second-run"))
    try:
        first.start()
        assert first_read.wait(5)
        second.start()
        first.join(8)
        second.join(8)
        assert not first.is_alive() and not second.is_alive()
        assert errors == []
        assert len(results) == 2
        with factory() as session:
            crystal = session.get(SkillCrystal, crystal_id)
            assert (crystal.hit_count, crystal.success_count) == (2, 2)
            assert set(crystal.replica_agent_ids) == {"agent-a", "agent-b"}
            assert len(session.exec(select(SkillShadowReport)).all()) == 2
    finally:
        event.remove(engine, "after_cursor_execute", pause_first_read)


def test_parallel_promotion_replays_one_complete_publication(publication_env):
    factory, _, vectors = publication_env
    crystal_id = _ready_crystal()
    start = threading.Barrier(2)

    def promote():
        start.wait(5)
        return TongpaoEngine(principal=_owner()).promote_crystal(crystal_id)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = list(workers.map(lambda _: promote(), range(2)))
    assert first["ok"] is second["ok"] is True
    assert first["memory_id"] == second["memory_id"]
    assert first["swarm_version"] == second["swarm_version"]
    with factory() as session:
        assert len(session.exec(select(MemoryItem)).all()) == 1
        assert len(session.exec(select(SwarmKnowledgeEvent)).all()) == 1
        assert len(session.exec(select(MemoryEdge)).all()) == 1
        assert (
            len(
                session.exec(
                    select(SkillPromotionAudit).where(SkillPromotionAudit.decision == "promoted")
                ).all()
            )
            == 1
        )
        assert len(session.exec(text("SELECT memory_id FROM memory_fts")).all()) == 1
    assert vectors.rows[first["memory_id"]]["domain"] == "federated"
    assert vectors.rows[first["memory_id"]]["shared_scope"] == "swarm_shared"


def test_vector_failure_reports_degradation_and_retry_repairs_same_publication(
    publication_env, monkeypatch
):
    factory, _, vectors = publication_env
    crystal_id = _ready_crystal()

    class UnavailableVectorStore(_VectorSink):
        def add(self, **kwargs):
            raise OSError("synthetic index outage")

    with monkeypatch.context() as outage:
        outage.setattr("lantai.retrieval.hybrid.get_vector_store", UnavailableVectorStore)
        first = TongpaoEngine(principal=_owner()).promote_crystal(crystal_id)
    assert first["ok"] is True
    assert first["vector_synced"] is False
    assert first["warnings"]
    repaired = TongpaoEngine(principal=_owner()).promote_crystal(crystal_id)
    assert repaired["vector_synced"] is True
    assert repaired["memory_id"] == first["memory_id"]
    assert repaired["swarm_version"] == first["swarm_version"]
    assert first["memory_id"] in vectors.rows
    with factory() as session:
        assert len(session.exec(select(MemoryItem)).all()) == 1
        assert len(session.exec(select(SwarmKnowledgeEvent)).all()) == 1


def test_promotion_refuses_callers_active_transaction_without_committing_it(publication_env):
    factory, _, vectors = publication_env
    crystal_id = _ready_crystal()
    with factory() as session:
        unrelated = MemoryItem(id="unrelated", content="caller-owned pending change")
        session.add(unrelated)
        with pytest.raises(ValueError, match="已有事务"):
            TongpaoEngine(session=session, principal=_owner()).promote_crystal(crystal_id)
        assert unrelated in session.new
        session.rollback()
    with factory() as session:
        assert session.exec(select(MemoryItem)).all() == []
        assert session.exec(select(SkillPromotionAudit)).all() == []
    assert vectors.rows == {}


def test_borrowed_skill_session_rollback_leaves_no_indexes(publication_env):
    factory, _, vectors = publication_env
    from lantai.services.mem_command import create_skill

    with factory() as session:
        result = create_skill(name="caller-skill", steps=["inspect"], session=session)
        assert result["ok"] is True
        assert vectors.rows == {}
        with factory() as observer:
            assert observer.exec(select(MemoryItem)).all() == []
        session.rollback()
    with factory() as session:
        assert session.exec(select(MemoryItem)).all() == []
        assert session.exec(text("SELECT memory_id FROM memory_fts")).all() == []
    assert vectors.rows == {}


def test_caller_savepoint_rollback_does_not_publish_a_phantom_vector(publication_env):
    factory, _, vectors = publication_env
    from lantai.services.mem_command import create_skill

    with factory() as session:
        session.connection().exec_driver_sql("BEGIN")
        with pytest.raises(RuntimeError, match="abandon savepoint"):
            with session.begin_nested():
                create_skill(name="abandoned", steps=["inspect"], session=session)
                raise RuntimeError("abandon savepoint")
        session.commit()
    with factory() as session:
        assert session.exec(select(MemoryItem)).all() == []
    assert vectors.rows == {}


def test_fts_failure_creates_neither_skill_nor_vector(publication_env):
    factory, _, vectors = publication_env
    from lantai.services.mem_command import create_skill

    with factory() as session:
        session.exec(text("DROP TABLE memory_fts"))
        session.commit()
    with pytest.raises(OperationalError, match="memory_fts"):
        create_skill(name="without-fts", steps=["inspect"])
    with factory() as session:
        assert session.exec(select(MemoryItem)).all() == []
    assert vectors.rows == {}


def test_borrowed_fts_failure_preserves_caller_work_without_partial_skill(publication_env):
    factory, _, vectors = publication_env
    from lantai.services.mem_command import create_skill

    with factory() as session:
        session.exec(text("DROP TABLE memory_fts"))
        session.commit()
    with factory() as session:
        session.add(MemoryItem(id="caller-keeps-work", content="unrelated"))
        session.flush()
        with pytest.raises(OperationalError, match="memory_fts"):
            create_skill(name="failed-borrowed-skill", steps=["inspect"], session=session)
        session.commit()
    with factory() as session:
        assert session.get(MemoryItem, "caller-keeps-work") is not None
        assert session.exec(select(MemoryItem).where(MemoryItem.memory_type == "skill")).all() == []
    assert vectors.rows == {}


def test_racing_borrowed_skill_creation_reuses_winner_without_aborting_caller(publication_env):
    factory, engine, vectors = publication_env
    from lantai.services.mem_command import create_skill

    winner = {}
    interleaved = False

    def insert_competitor(connection, cursor, statement, parameters, context, executemany):
        nonlocal interleaved
        if statement == "BEGIN IMMEDIATE" and not interleaved:
            interleaved = True
            winner.update(create_skill(name="racing-skill", steps=["inspect"], principal=_owner()))

    event.listen(engine, "before_cursor_execute", insert_competitor)
    try:
        with factory() as session:
            result = create_skill(
                name="racing-skill", steps=["inspect"], principal=_owner(), session=session
            )
            session.add(MemoryItem(id="caller-survives", content="unrelated"))
            session.commit()
    finally:
        event.remove(engine, "before_cursor_execute", insert_competitor)

    assert interleaved
    assert result["dedup"] is True
    assert result["memory_id"] == winner["memory_id"]
    with factory() as session:
        assert session.get(MemoryItem, "caller-survives") is not None
        assert (
            len(session.exec(select(MemoryItem).where(MemoryItem.memory_type == "skill")).all())
            == 1
        )
    assert set(vectors.rows) == {winner["memory_id"]}


def test_scope_conflict_does_not_rollback_callers_unrelated_work(publication_env):
    factory, _, _ = publication_env
    from lantai.services.mem_command import create_skill

    original = create_skill(name="same-content", steps=["inspect"], principal=_owner())
    with factory() as session:
        session.add(MemoryItem(id="keep-caller-work", content="unrelated"))
        session.flush()
        with pytest.raises(IntegrityError):
            create_skill(
                name="same-content", steps=["inspect"], principal=_owner("agent-b"), session=session
            )
        session.commit()
    with factory() as session:
        assert session.get(MemoryItem, "keep-caller-work") is not None
        assert session.get(MemoryItem, original["memory_id"]).agent_id == "agent-a"


def test_parallel_replay_of_one_shadow_execution_counts_once(publication_env):
    factory, _, _ = publication_env
    owner = TongpaoEngine(principal=_owner())
    crystal_id = owner.register_crystal(
        CrystalDraft("one-execution", "before release", ["run tests", "inspect results"], 1, 0)
    )
    version = owner.evaluate_crystal(crystal_id)["verification_hash"]
    start = threading.Barrier(2)

    def report():
        start.wait(5)
        return TongpaoEngine(principal=_owner()).record_shadow_result(
            crystal_id,
            agent_id="agent-a",
            success=True,
            verification_hash=version,
            execution_id="same-execution",
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: report(), range(2)))
    assert [result["success_count"] for result in results] == [1, 1]
    with factory() as session:
        assert len(session.exec(select(SkillShadowReport)).all()) == 1
        assert session.get(SkillCrystal, crystal_id).success_count == 1


@pytest.mark.parametrize("remove", [False, True])
def test_caller_disabling_created_skill_before_commit_does_not_index_it(publication_env, remove):
    factory, _, vectors = publication_env
    from lantai.services.mem_command import create_skill

    with factory() as session:
        result = create_skill(name="disabled-before-commit", steps=["inspect"], session=session)
        memory = session.get(MemoryItem, result["memory_id"])
        if remove:
            session.delete(memory)
        else:
            memory.status = "retracted"
            session.add(memory)
        session.commit()
    assert vectors.rows == {}
