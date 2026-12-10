"""Real Chroma resources must end with the test that created their clients."""

from contextlib import nullcontext

import chromadb
import pytest
from chromadb.config import Settings as ChromaSettings

from tests.support.chroma_lifecycle import owned_chroma_clients


@pytest.mark.parametrize("body_error", [False, True])
def test_owned_clients_release_the_database_for_a_fresh_system(tmp_path, body_error):
    path = str(tmp_path / "owned")
    settings = ChromaSettings(anonymized_telemetry=False)
    client = None
    try:
        expected = pytest.raises(RuntimeError, match="body failed") if body_error else nullcontext()
        with expected:
            with owned_chroma_clients():
                client = chromadb.PersistentClient(path=path, settings=settings)
                collection = client.create_collection("synthetic", embedding_function=None)
                collection.add(ids=["row"], embeddings=[[1.0, 0.0, 0.0]])
                assert collection.count() == 1
                if body_error:
                    raise RuntimeError("body failed")
        # Different system settings are accepted only after all old references close.
        with chromadb.PersistentClient(
            path=path,
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
        ) as reopened:
            assert reopened.get_collection("synthetic", embedding_function=None).count() == 1
    finally:
        if client is not None:
            client.close()


def test_existing_client_keeps_its_shared_system_after_owned_clients_close(tmp_path):
    path = str(tmp_path / "shared")
    settings = ChromaSettings(anonymized_telemetry=False)
    with chromadb.PersistentClient(path=path, settings=settings) as existing:
        collection = existing.create_collection("synthetic", embedding_function=None)
        collection.add(ids=["row"], embeddings=[[1.0, 0.0, 0.0]])
        with owned_chroma_clients():
            first = chromadb.PersistentClient(path=path, settings=settings)
            second = chromadb.PersistentClient(path=path, settings=settings)
            first.close()
            assert second.get_collection("synthetic", embedding_function=None).count() == 1
        assert existing.get_collection("synthetic", embedding_function=None).count() == 1
        with pytest.raises(ValueError, match="different settings"):
            chromadb.PersistentClient(
                path=path,
                settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
            )
    with chromadb.PersistentClient(
        path=path, settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True)
    ) as reopened:
        assert reopened.get_collection("synthetic", embedding_function=None).count() == 1


def test_closed_owned_store_is_not_reused_by_the_lazy_factory(tmp_path, monkeypatch):
    from lantai.core.settings import settings
    from lantai.storage import vector_store

    monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "store"))
    monkeypatch.setattr(vector_store, "_store", None)
    with owned_chroma_clients():
        original = vector_store.get_vector_store()
        original.add(["row"], [[1.0, 0.0, 0.0]], [{}])
        assert original.has("row")
    reopened = vector_store.get_vector_store()
    assert reopened is not original
    assert reopened.has("row")


def test_owned_replacement_restores_the_preexisting_store(tmp_path, monkeypatch):
    from lantai.core.settings import settings
    from lantai.storage import vector_store

    monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "previous"))
    monkeypatch.setattr(vector_store, "_store", None)
    previous = vector_store.get_vector_store()
    previous.add(["previous-row"], [[1.0, 0.0, 0.0]], [{}])
    with owned_chroma_clients():
        monkeypatch.setattr(settings, "CHROMADB_PATH", str(tmp_path / "replacement"))
        vector_store._store = None
        replacement = vector_store.get_vector_store()
        replacement.add(["replacement-row"], [[0.0, 1.0, 0.0]], [{}])
        assert replacement.has("replacement-row")
    assert vector_store.get_vector_store() is previous
    assert previous.has("previous-row")


def test_close_failure_propagates_after_other_owned_clients_are_released(tmp_path, monkeypatch):
    paths = [str(tmp_path / name) for name in ("first", "second")]
    settings = ChromaSettings(anonymized_telemetry=False)
    with pytest.raises(RuntimeError, match="close failed"):
        with monkeypatch.context() as patch:
            with owned_chroma_clients():
                first = chromadb.PersistentClient(path=paths[0], settings=settings)
                second = chromadb.PersistentClient(path=paths[1], settings=settings)
                first.create_collection("synthetic", embedding_function=None)
                second.create_collection("synthetic", embedding_function=None)
                close = second.close

                def failing_close():
                    close()
                    raise RuntimeError("close failed")

                patch.setattr(second, "close", failing_close)
    for path in paths:
        with chromadb.PersistentClient(
            path=path,
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
        ) as reopened:
            assert reopened.get_collection("synthetic", embedding_function=None).count() == 0


@pytest.fixture(scope="module")
def module_client(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("module-client"))
    with chromadb.PersistentClient(
        path=path, settings=ChromaSettings(anonymized_telemetry=False)
    ) as client:
        collection = client.create_collection("synthetic", embedding_function=None)
        collection.add(ids=["module-row"], embeddings=[[1.0, 0.0, 0.0]])
        yield client


@pytest.mark.parametrize("iteration", range(2))
def test_module_owned_client_survives_function_cleanup(module_client, iteration):
    assert module_client.get_collection("synthetic", embedding_function=None).count() == 1
