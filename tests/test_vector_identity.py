"""Real persistent collection identity and safe refusal; no storage substitutes."""

import chromadb
import pytest
from chromadb.config import Settings as ChromaSettings

from lantai.core.settings import settings
from lantai.storage.vector_store import ChromaVectorStore


@pytest.fixture
def identity_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "vectors"))
    monkeypatch.setattr(settings, "EMBED_MODEL", "synthetic-model-a")
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "https://vectors.example.test/v1")


def test_each_new_vector_records_its_generation_contract(identity_env):
    store = ChromaVectorStore()
    store.add(["tagged"], [[1.0, 0.0]], [{"lane": "fact", "lantai:embedding:model": "forged"}])
    metadata = store._collection.get(ids=["tagged"], include=["metadatas"])["metadatas"][0]
    identity = store.identity_status()["stored"]
    for key in ("version", "model", "endpoint", "generation"):
        assert metadata["lantai:embedding:" + key] == identity[key]
    assert metadata["lantai:embedding:dimensions"] == 2


@pytest.mark.parametrize("damage", ["missing", "model", "generation", "dimensions"])
def test_search_refuses_unverified_rows_without_rewriting_them(identity_env, damage):
    store = ChromaVectorStore()
    store.add(["trusted"], [[1.0, 0.0]], [{"lane": "fact"}])
    metadata = store._collection.get(ids=["trusted"], include=["metadatas"])["metadatas"][0]
    if damage == "missing":
        metadata = {"lane": "fact"}
    else:
        metadata["lantai:embedding:" + damage] = 99 if damage == "dimensions" else "other"
    store._collection.add(ids=["unverified"], embeddings=[[1.0, 0.0]], metadatas=[metadata])
    before = store._collection.get(ids=["unverified"], include=["metadatas"])
    reason = "unknown" if damage == "missing" else "mismatch"
    with pytest.raises(ValueError, match=f"embedding identity {reason}"):
        store.search([1.0, 0.0], 10)
    assert store._collection.get(ids=["unverified"], include=["metadatas"]) == before
    store.delete(["unverified"])
    assert store.search([1.0, 0.0], 10)[0]["id"] == "trusted"


@pytest.mark.parametrize("damage", ["model", "row_missing", "row_generation"])
def test_mismatch_trace_states_why_keyword_fallback_was_used(tmp_path, damage):
    from lantai.core.acl import Principal
    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.eval.deterministic_env import staged_deterministic_env
    from lantai.models.tables import MemoryItem
    from lantai.retrieval.hybrid import hybrid_search
    from lantai.storage import db
    from lantai.storage.fts import sync_fts
    from lantai.storage.vector_store import get_vector_store

    original_model = settings.EMBED_MODEL
    # Undo the mismatch before the staged environment restores its model.
    with staged_deterministic_env(tmp_path), pytest.MonkeyPatch.context() as monkeypatch:
        owner = Principal(user_id="synthetic-owner")
        with db.get_session() as session:
            item = MemoryItem(id="trace-one", user_id=owner.user_id, content="合成设备维护")
            session.add(item)
            sync_fts(session, item.id, item.content)
            session.commit()
        get_vector_store().add(
            ["trace-one"],
            embed_for_eval(["合成设备维护"]),
            [{"user_id": owner.user_id, "lane": "general"}],
        )
        if damage == "model":
            monkeypatch.setattr(settings, "EMBED_MODEL", "synthetic-other-model")
        else:
            store = get_vector_store()
            metadata = store._collection.get(ids=["trace-one"], include=["metadatas"])["metadatas"][
                0
            ]
            if damage == "row_missing":
                metadata = {"user_id": owner.user_id, "lane": "general"}
            else:
                metadata["lantai:embedding:generation"] = "other-generation"
            store._collection.add(
                ids=["unverified"],
                embeddings=embed_for_eval(["合成设备维护"]),
                metadatas=[metadata],
            )
        hits, trace = hybrid_search("合成设备维护", principal=owner, trace=True, use_rerank=False)
        assert "trace-one" in {hit["memory"]["id"] for hit in hits}
        vector_step = next(row for row in trace if row["step"] == "vector_search")
        assert vector_step["vector_disabled_reason"] == (
            "embed_identity_unknown" if damage == "row_missing" else "embed_model_mismatch"
        )
    assert original_model == settings.EMBED_MODEL


def test_identity_persists_and_same_dimension_model_change_refuses(identity_env, monkeypatch):
    store = ChromaVectorStore()
    store.add(["original"], [[1.0, 0.0]], [{"lane": "fact"}])
    identity = store.identity_status()
    assert identity["status"] == "compatible"
    assert identity["stored"]["model"] == "synthetic-model-a"
    assert identity["stored"]["dimensions"] == 2
    assert identity["stored"]["generation"]
    reopened = ChromaVectorStore()
    assert reopened.identity_status()["stored"] == identity["stored"]
    monkeypatch.setattr(settings, "EMBED_MODEL", "synthetic-model-b")
    assert reopened.identity_status()["status"] == "mismatch"
    with pytest.raises(ValueError, match="identity mismatch"):
        reopened.search([1.0, 0.0], 1)
    with pytest.raises(ValueError, match="identity mismatch"):
        reopened.add(["new"], [[0.0, 1.0]], [{"lane": "fact"}])
    assert reopened.has("original")
    assert not reopened.has("new")
    reopened.delete(["original"])
    assert not reopened.has("original")


def test_provider_change_is_checked_and_credentials_never_persist(identity_env, monkeypatch):
    monkeypatch.setattr(
        settings,
        "OPENAI_BASE_URL",
        "https://username:password@vectors.example.test/v1?api_key=secret",
    )
    store = ChromaVectorStore()
    store.add(["one"], [[1.0, 0.0]], [{"lane": "fact"}])
    metadata = str(store._collection.metadata)
    assert "username" not in metadata and "password" not in metadata and "secret" not in metadata
    assert store.identity_status()["stored"]["endpoint"] == "https://vectors.example.test/v1"
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", "https://other.example.test/v1")
    with pytest.raises(ValueError, match="identity mismatch"):
        store.search([1.0, 0.0], 1)


def test_nonempty_legacy_collection_stays_unknown_and_unmodified(identity_env):
    client = chromadb.PersistentClient(
        path=settings.CHROMADB_PATH, settings=ChromaSettings(anonymized_telemetry=False)
    )
    collection = client.create_collection("remembrance_vectors", embedding_function=None)
    collection.add(ids=["legacy"], embeddings=[[1.0, 0.0]])
    before = collection.metadata
    store = ChromaVectorStore()
    assert store.identity_status()["status"] == "unknown"
    assert store._collection.metadata == before
    with pytest.raises(ValueError, match="identity unknown"):
        store.search([1.0, 0.0], 1)
    with pytest.raises(ValueError, match="identity unknown"):
        store.add(["new"], [[0.0, 1.0]], [{"lane": "fact"}])
    assert store.has("legacy") and not store.has("new")


def test_invalid_first_batch_does_not_certify_or_write_vectors(identity_env):
    store = ChromaVectorStore()
    before = store.identity_status()["stored"]
    with pytest.raises(ValueError):
        store.add(["x", "y"], [[1.0, 0.0], [1.0, 0.0, 0.0]], [{"lane": "fact"}] * 2)
    assert not store.has("x") and not store.has("y")
    assert store.identity_status()["stored"] == before


def test_health_exposes_model_mismatch(param_env, identity_env, monkeypatch):
    from lantai.api.routes_health import health_deep
    from lantai.storage import vector_store

    store = ChromaVectorStore()
    store.add(["health"], [[1.0, 0.0]], [{"lane": "fact"}])
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    with monkeypatch.context() as patcher:
        patcher.setattr(vector_store, "get_vector_store", lambda: store)
        assert health_deep()["embedding_identity"]["status"] == "compatible"
        patcher.setattr(settings, "EMBED_MODEL", "synthetic-model-b")
        result = health_deep()
    assert result["embedding_identity"]["status"] == "mismatch"
    assert result["checks"]["embedding"].startswith("fail:")
    assert not result["ok"]


def test_failed_dimension_recording_leaves_explicit_unknown(identity_env, monkeypatch):
    store = ChromaVectorStore()

    def fail_recording(*args, **kwargs):
        raise RuntimeError("synthetic metadata write failure")

    with monkeypatch.context() as patcher:
        patcher.setattr(type(store._collection), "modify", fail_recording)
        with pytest.raises(RuntimeError, match="metadata write"):
            store.add(["written"], [[1.0, 0.0]], [{"lane": "fact"}])
    assert store.has("written")
    assert store.identity_status()["status"] == "unknown"
    with pytest.raises(ValueError, match="identity unknown"):
        store.search([1.0, 0.0], 1)
