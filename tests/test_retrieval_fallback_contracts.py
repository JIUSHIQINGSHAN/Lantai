"""Real SQL/FTS contracts across retrieval and vector degradation paths."""

from datetime import timedelta
from functools import partial
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from lantai.api import routes_search
from lantai.api.routes_search import search
from lantai.core.auth import Principal
from lantai.core.settings import settings
from lantai.core.time import utcnow
from lantai.models.schemas import SearchReq
from lantai.models.tables import MemoryEdge, MemoryItem, RetrievalEvent
from lantai.retrieval import hybrid
from lantai.storage import db
from lantai.storage.fts import init_fts, sync_fts


def _engine(path):
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    raw = engine.raw_connection()
    try:
        init_fts(raw)
    finally:
        raw.close()
    return engine


@pytest.fixture
def engine(tmp_path):
    engine = _engine(tmp_path / "retrieval.sqlite")
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def external_models(monkeypatch):
    monkeypatch.setattr(hybrid, "embed", lambda texts: [[0.1] * 8 for _ in texts])
    monkeypatch.setattr(
        "lantai.retrieval.intent.chat_json",
        lambda *args, **kwargs: {"intent": "fact_lookup", "reason": "synthetic"},
    )


def _principal(session_id="session-current"):
    return Principal(
        user_id="audit-user",
        tenant_id="audit-tenant",
        session_id=session_id,
        allowed_lanes=["general"],
    )


def _seed(engine, rows):
    with Session(engine) as session:
        for mid, content, session_id, created_at in rows:
            session.add(
                MemoryItem(
                    id=mid,
                    memory_type="semantic",
                    key=mid,
                    content=content,
                    lane="general",
                    status="active",
                    user_id="audit-user",
                    tenant_id="audit-tenant",
                    session_id=session_id,
                    created_at=created_at,
                )
            )
            sync_fts(session, mid, content)
        session.commit()


def _vector_path(monkeypatch, mode, ids):
    def vector_search(*args, **kwargs):
        if mode == "error":
            raise RuntimeError("synthetic vector failure")
        if mode == "empty":
            return []
        return [{"id": mid, "distance": 0.1 + i * 0.01} for i, mid in enumerate(ids)]

    monkeypatch.setattr(hybrid, "get_vector_store", lambda: SimpleNamespace(search=vector_search))


@pytest.mark.parametrize("mode", ["hit", "empty", "error"])
@pytest.mark.parametrize("echo_enabled", [False, True])
def test_echo_candidates_are_identical_across_vector_paths(engine, monkeypatch, mode, echo_enabled):
    now = utcnow()
    ids = ["fresh", "old", "other-session"]
    _seed(
        engine,
        [
            (ids[0], "quasar fresh", "session-current", now),
            (ids[1], "quasar old", "session-current", now - timedelta(hours=2)),
            (ids[2], "quasar other", "session-other", now),
        ],
    )
    _vector_path(monkeypatch, mode, ids)
    with Session(engine) as session:
        results, trace = hybrid.hybrid_search(
            "quasar",
            top_k=10,
            use_rerank=False,
            trace=True,
            session=session,
            principal=_principal(),
            params=hybrid.RetrievalParams(
                echo_suppress_enabled=echo_enabled,
                hierarchical_layer="all",
                episode_credit_enabled=False,
            ),
            enable_shiyi=True,
        )
    expected = set(ids[1:] if echo_enabled else ids)
    assert {result["memory"]["id"] for result in results} == expected
    vector_trace = next(step for step in trace if step["step"] == "vector_search")
    assert vector_trace["fallback"] is (mode != "hit")
    assert any(step["step"] == "fallback_fts" for step in trace) is (mode != "hit")


@pytest.mark.parametrize("mode", ["hit", "empty", "error"])
def test_echo_without_session_keeps_candidates(engine, monkeypatch, mode):
    _seed(engine, [("fresh", "quasar fresh", "session-current", utcnow())])
    _vector_path(monkeypatch, mode, ["fresh"])
    with Session(engine) as session:
        results = hybrid.hybrid_search(
            "quasar",
            use_rerank=False,
            session=session,
            principal=_principal(None),
            params=hybrid.RetrievalParams(echo_suppress_enabled=True, hierarchical_layer="all"),
        )
    assert [result["memory"]["id"] for result in results] == ["fresh"]


@pytest.mark.parametrize("mode", ["hit", "empty", "error"])
def test_echo_empty_rest_search_records_one_zero_result_event(engine, monkeypatch, mode):
    _seed(engine, [("fresh", "quasar fresh", "session-current", utcnow())])
    _vector_path(monkeypatch, mode, ["fresh"])
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(settings, "ECHO_SUPPRESS_ENABLED", True)
    monkeypatch.setattr(settings, "HIERARCHICAL_LAYER_DEFAULT", "all")
    response = search(SearchReq(query="quasar", force=True, use_rerank=False), ctx=_principal())
    assert response["results"] == []
    assert response["event_id"]
    with Session(engine) as session:
        events = session.exec(select(RetrievalEvent)).all()
        assert len(events) == 1
        event = events[0]
        assert event.id == response["event_id"]
        assert event.zero_result is True
        assert event.result_ids == event.result_scores == []
        assert event.session_id == "session-current"
        assert event.user_id == "audit-user"
        assert event.tenant_id == "audit-tenant"


@pytest.mark.parametrize("mode", ["hit", "rerank", "empty", "error"])
def test_supersedes_uses_uncommitted_explicit_session_not_global_database(
    engine, tmp_path, monkeypatch, mode
):
    rows = [
        ("old", "quasar original value", None, utcnow()),
        ("new", "quasar corrected value", None, utcnow()),
    ]
    _seed(engine, rows)
    decoy = _engine(tmp_path / "decoy.sqlite")
    _seed(decoy, rows)
    with Session(decoy) as session:
        session.add(
            MemoryEdge(
                id="decoy-edge",
                source_memory_id="old",
                target_memory_id="new",
                relation="supersedes",
            )
        )
        session.commit()
    global_calls = []

    def global_session():
        global_calls.append(True)
        return Session(decoy)

    monkeypatch.setattr(db, "get_session", global_session)
    _vector_path(monkeypatch, mode, ["old", "new"])

    def rerank(query, docs, top_k, **kwargs):
        return [
            {"index": docs.index("quasar original value"), "score": 0.9},
            {"index": docs.index("quasar corrected value"), "score": 0.8},
        ]

    monkeypatch.setattr(hybrid, "rerank", rerank)
    try:
        with Session(engine) as session:
            session.add(
                MemoryEdge(
                    id="uncommitted-edge",
                    source_memory_id="new",
                    target_memory_id="old",
                    relation="supersedes",
                )
            )
            session.flush()
            with Session(engine) as observer:
                assert observer.get(MemoryEdge, "uncommitted-edge") is None
            results = hybrid.hybrid_search(
                "quasar",
                top_k=2,
                use_rerank=mode == "rerank",
                explain=True,
                session=session,
                principal=_principal(),
                params=hybrid.RetrievalParams(
                    supersedes_enabled=True,
                    reranker_enabled=mode == "rerank",
                    echo_suppress_enabled=False,
                    hierarchical_layer="all",
                    episode_credit_enabled=False,
                ),
            )
            assert [result["memory"]["id"] for result in results] == ["new", "old"]
            assert results[0]["score"] > results[1]["score"]
            assert results[1]["explain"]["superseded_by"] == ["new"]
            assert global_calls == []
            with Session(engine) as observer:
                assert observer.get(MemoryEdge, "uncommitted-edge") is None
    finally:
        decoy.dispose()


def _remedy_path(engine, monkeypatch, mode, ids):
    if mode == "orphan":
        _vector_path(monkeypatch, "hit", ["missing-vector-row"])
    elif mode == "filtered":
        # A stale FTS row reaches the active-status filter, then invokes the
        # keyword path's second remedy gate. The source remains real SQL/FTS.
        _seed(engine, [("retracted", "postgressql", None, utcnow())])
        with Session(engine) as session:
            item = session.get(MemoryItem, "retracted")
            item.status = "retracted"
            session.add(item)
            session.commit()
        _vector_path(monkeypatch, "empty", ids)
    else:
        _vector_path(monkeypatch, mode, ids)


@pytest.mark.parametrize("mode", ["hit", "empty", "error", "orphan", "filtered"])
def test_shiyi_remedy_obeys_echo_and_keeps_old_or_other_session_rows(engine, monkeypatch, mode):
    now = utcnow()
    ids = ["fresh", "old", "other-session"]
    _seed(
        engine,
        [
            (ids[0], "postgresql fresh", "session-current", now),
            (ids[1], "postgresql old", "session-current", now - timedelta(hours=2)),
            (ids[2], "postgresql other", "session-other", now),
        ],
    )
    _remedy_path(engine, monkeypatch, mode, ids)
    with Session(engine) as session:
        results, trace = hybrid.hybrid_search(
            "postgressql",
            top_k=10,
            use_rerank=False,
            trace=True,
            session=session,
            principal=_principal(),
            params=hybrid.RetrievalParams(
                echo_suppress_enabled=True,
                hierarchical_layer="all",
                episode_credit_enabled=False,
            ),
            enable_shiyi=True,
        )
    assert {result["memory"]["id"] for result in results} == {"old", "other-session"}
    if mode != "hit":
        assert all(result["is_remedied"] for result in results)
        remedy_step = next(step for step in trace if step["step"].startswith("shiyi_remedy"))
        assert remedy_step["candidate_count"] == 2


@pytest.mark.parametrize("mode", ["hit", "empty", "error", "orphan", "filtered"])
def test_shiyi_echo_only_results_still_record_one_zero_result_event(engine, monkeypatch, mode):
    _seed(engine, [("fresh", "postgresql", "session-current", utcnow())])
    _remedy_path(engine, monkeypatch, mode, ["fresh"])
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(settings, "ECHO_SUPPRESS_ENABLED", True)
    monkeypatch.setattr(settings, "HIERARCHICAL_LAYER_DEFAULT", "all")
    # Enable the existing opt-in while retaining the real search handler,
    # retrieval implementation, Shiyi engine and event writer.
    monkeypatch.setattr(
        routes_search, "hybrid_search", partial(hybrid.hybrid_search, enable_shiyi=True)
    )
    response = search(
        SearchReq(query="postgressql", force=True, use_rerank=False),
        trace=True,
        ctx=_principal(),
    )
    assert response["results"] == []
    assert response["event_id"]
    with Session(engine) as session:
        events = session.exec(select(RetrievalEvent)).all()
        assert len(events) == 1
        event = events[0]
        assert event.id == response["event_id"]
        assert event.zero_result is True
        assert event.result_ids == event.result_scores == []
        assert event.session_id == "session-current"
        assert event.user_id == "audit-user"
        assert event.tenant_id == "audit-tenant"
