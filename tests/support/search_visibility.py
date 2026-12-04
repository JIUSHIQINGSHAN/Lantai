"""Real storage seeds for search visibility contracts."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.engine import URL
from sqlmodel import Session, SQLModel, create_engine

from lantai.core.settings import settings
from lantai.models.tables import MemoryItem
from lantai.retrieval import hybrid, intent
from lantai.storage import db
from lantai.storage.fts import init_fts, sync_fts
from lantai.storage.vector_store import ChromaVectorStore

ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)
VIEW = datetime(2026, 7, 2, tzinfo=UTC)


@pytest.fixture
def visibility_env(monkeypatch, tmp_path):
    engine = create_engine(
        URL.create("sqlite", database=str(tmp_path / "visibility.sqlite")),
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    with engine.connect() as connection:
        init_fts(connection.connection.driver_connection)

    def sessions():
        return Session(engine)

    monkeypatch.setattr(db, "get_session", sessions)
    monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "chroma"))
    vector = ChromaVectorStore()
    monkeypatch.setattr(hybrid, "get_vector_store", lambda: vector)
    monkeypatch.setattr(hybrid, "embed", lambda texts, **kw: [[1.0, 0.0, 0.0] for _ in texts])
    monkeypatch.setattr(
        intent,
        "chat_json",
        lambda *args, **kw: {"intent": "fact_lookup", "candidate_n": 10, "hypotheses": []},
    )
    monkeypatch.setattr(settings, "LIGHTMEM_GRAPH_ENABLED", False)
    yield sessions, vector
    engine.dispose()


def seed_memory(env, memory_id, content="visibility beacon", *, indexed=True, **overrides):
    sessions, vector = env
    values = {
        "id": memory_id,
        "key": memory_id,
        "content": content,
        "memory_type": "semantic",
        "namespace": "work",
        "user_id": "default",
        "status": "active",
        "lane": "general",
        "created_at": ORIGIN,
        "valid_from": ORIGIN,
    }
    values.update(overrides)
    with sessions() as session:
        memory = MemoryItem(**values)
        session.add(memory)
        session.flush()
        sync_fts(session, memory.id, memory.content)
        session.commit()
    if indexed:
        vector.add(
            [memory_id],
            [[1.0, 0.0, 0.0]],
            [{"user_id": values["user_id"] or "", "lane": values["lane"], "domain": "user"}],
        )
    return memory_id
