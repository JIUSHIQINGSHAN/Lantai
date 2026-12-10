"""向量存储抽象层（当前提供内嵌 ChromaDB 实现，预留存储后端扩展点）"""

from abc import ABC, abstractmethod
from threading import RLock
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from lantai.core.settings import settings

_IDENTITY_PREFIX = "lantai:embedding:"
# Embedded storage is a single-process deployment. Share the metadata/write
# lock across store instances so a first write cannot observe partial identity.
_IDENTITY_LOCK = RLock()


def embedding_endpoint_identity(url: str) -> str:
    """Provider identity without URL credentials, query strings or fragments."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        host += f":{parsed.port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path.rstrip("/"), "", ""))


class VectorStore(ABC):
    @abstractmethod
    def add(self, ids: list[str], embeddings: list[list[float]], metadatas: list[dict]): ...

    @abstractmethod
    def search(
        self, query_embedding: list[float], top_k: int, filters: dict | None = None
    ) -> list[dict]:
        """返回 [{"id": str, "distance": float, "metadata": dict}]"""
        ...

    @abstractmethod
    def delete(self, ids: list[str]): ...

    @abstractmethod
    def has(self, id: str) -> bool:
        """条目在场核查（复原路径三层自查用；不做任何嵌入计算）。"""
        ...


class ChromaVectorStore(VectorStore):
    """ChromaDB 内嵌向量存储，无需外部服务"""

    def __init__(self):
        import chromadb
        from chromadb.config import Settings as ChromaSettings

        self._client = chromadb.PersistentClient(
            path=settings.CHROMADB_PATH,
            settings=ChromaSettings(anonymized_telemetry=False),
        )
        # DD-08 命名规范：既有数据库平滑兼容旧名 remembrance_vectors，全新初始化使用 lantai_vectors
        raw_existing = self._client.list_collections()
        existing = [c if isinstance(c, str) else getattr(c, "name", str(c)) for c in raw_existing]
        coll_name = "remembrance_vectors" if "remembrance_vectors" in existing else "lantai_vectors"
        self._collection = self._client.get_or_create_collection(
            name=coll_name,
            configuration={"hnsw": {"space": "cosine"}},
            # Embeddings come from Lantai. Never fall back to Chroma's default model.
            embedding_function=None,
        )
        self._identity_lock = _IDENTITY_LOCK
        with self._identity_lock:
            get_collection = getattr(self._client, "get_collection", None)
            if callable(get_collection):
                self._collection = get_collection(coll_name, embedding_function=None)
            metadata = getattr(self._collection, "metadata", None) or {}
            count = self._collection_count()
            # Configuration cannot certify which model generated old vectors.
            if not any(k.startswith(_IDENTITY_PREFIX) for k in metadata) and not count:
                modify = getattr(self._collection, "modify", None)
                if callable(modify):
                    modify(
                        metadata={
                            **metadata,
                            _IDENTITY_PREFIX + "version": 1,
                            _IDENTITY_PREFIX + "model": settings.EMBED_MODEL,
                            _IDENTITY_PREFIX + "endpoint": embedding_endpoint_identity(
                                settings.OPENAI_BASE_URL
                            ),
                            _IDENTITY_PREFIX + "dimensions": 0,
                            _IDENTITY_PREFIX + "generation": uuid4().hex,
                        }
                    )

    def _collection_count(self) -> int:
        count = getattr(self._collection, "count", None)
        if callable(count):
            return int(count())
        return 0

    def identity_status(self) -> dict:
        """Inspect the physical collection; never certify unknown existing data."""
        with self._identity_lock:
            return self._inspect_identity()

    def _inspect_identity(self) -> dict:
        name = getattr(self._collection, "name", None) or "lantai_vectors"
        get_collection = getattr(self._client, "get_collection", None)
        if callable(get_collection):
            self._collection = get_collection(name, embedding_function=None)
        metadata = getattr(self._collection, "metadata", None) or {}
        stored = {
            name: metadata.get(_IDENTITY_PREFIX + name)
            for name in ("version", "model", "endpoint", "dimensions", "generation")
        }
        expected = {
            "model": settings.EMBED_MODEL,
            "endpoint": embedding_endpoint_identity(settings.OPENAI_BASE_URL),
        }
        dimensions = stored["dimensions"]
        complete = (
            stored["version"] == 1
            and all(
                isinstance(stored[k], str) and stored[k]
                for k in ("model", "endpoint", "generation")
            )
            and type(dimensions) is int
            and dimensions >= 0
            and (dimensions > 0 or self._collection_count() == 0)
        )
        state = "unknown"
        if complete:
            state = "compatible" if all(stored[k] == v for k, v in expected.items()) else "mismatch"
        return {
            "status": state,
            "collection": self._collection.name,
            "stored": stored,
            "expected": expected,
        }

    def _require_identity(self, dimensions: int) -> dict:
        identity = self.identity_status()
        state = identity["status"]
        if state != "compatible":
            raise ValueError(
                f"embedding identity {state} for collection {identity['collection']}; "
                "向量生成身份未知或不匹配；请保留旧库并在独立新库重新生成，禁止自动冒认。"
            )
        stored_dimensions = identity["stored"]["dimensions"]
        if stored_dimensions and stored_dimensions != dimensions:
            from chromadb.errors import InvalidArgumentError

            raise InvalidArgumentError(
                f"embedding dimension mismatch: collection={stored_dimensions}, input={dimensions}"
            )
        return identity

    def add(self, ids: list[str], embeddings: list[list[float]], metadatas: list[dict]):
        if not ids:
            return
        if len(embeddings) != len(ids) or not embeddings or not embeddings[0]:
            raise ValueError("one nonempty embedding is required per id")
        dimensions = len(embeddings[0])
        if any(len(vector) != dimensions for vector in embeddings):
            raise ValueError("all embedding dimensions must match")
        with self._identity_lock:
            identity = self._require_identity(dimensions)
            if len(metadatas) != len(ids):
                raise ValueError("one metadata mapping is required per id")
            contract = {_IDENTITY_PREFIX + key: value for key, value in identity["stored"].items()}
            contract[_IDENTITY_PREFIX + "dimensions"] = dimensions
            tagged = [{**metadata, **contract} for metadata in metadatas]
            self._collection.upsert(ids=ids, embeddings=embeddings, metadatas=tagged)
            if not identity["stored"]["dimensions"]:
                self._collection.modify(
                    metadata={
                        **(self._collection.metadata or {}),
                        _IDENTITY_PREFIX + "dimensions": dimensions,
                    }
                )

    def search(
        self, query_embedding: list[float], top_k: int, filters: dict | None = None
    ) -> list[dict]:
        with self._identity_lock:
            identity = self._require_identity(len(query_embedding))
            kwargs = {
                "query_embeddings": [query_embedding],
                "n_results": top_k,
                "include": ["distances", "metadatas"],
            }
            if filters:
                kwargs["where"] = filters
            result = self._collection.query(**kwargs)
            if not result["ids"]:
                return []
            rows = []
            for i, ident in enumerate(result["ids"][0]):
                metadata = (result["metadatas"][0][i] or {}) if result["metadatas"] else {}
                contract = {key: metadata.get(_IDENTITY_PREFIX + key) for key in identity["stored"]}
                if any(value is None for value in contract.values()):
                    raise ValueError(f"embedding identity unknown for vector row {ident}")
                if contract != identity["stored"]:
                    raise ValueError(f"embedding identity mismatch for vector row {ident}")
                rows.append(
                    {
                        "id": ident,
                        "distance": float(result["distances"][0][i]),
                        "metadata": {
                            key: value
                            for key, value in metadata.items()
                            if not key.startswith(_IDENTITY_PREFIX)
                        },
                    }
                )
            return rows

    def delete(self, ids: list[str]):
        if ids:
            self._collection.delete(ids=ids)

    def has(self, id: str) -> bool:
        found = self._collection.get(ids=[id], include=[])
        return bool(found and found.get("ids"))


# 全局单例
_store: VectorStore | None = None


def get_vector_store() -> VectorStore:
    global _store
    if _store is None:
        if settings.VECTOR_STORE_TYPE == "chromadb":
            _store = ChromaVectorStore()
        else:
            raise ValueError(f"Unknown vector store: {settings.VECTOR_STORE_TYPE}")
    return _store
