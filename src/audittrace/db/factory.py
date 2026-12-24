"""Database factory pattern for dependency injection.

All public entry points emit observability events via @log_call so the
factory layer (a critical trust boundary in the audit story) is visible
in logs, traces, and metrics.
"""

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Any, Protocol

import chromadb
from chromadb.errors import DuplicateIDError

from audittrace.logging_config import log_call

logger = logging.getLogger(__name__)

# Retry budget for the initial ChromaDB handshake. The Chroma SDK calls
# get_user_identity() synchronously in HttpClient.__init__; under a service
# mesh (Istio), the outbound call can hit Envoy before xDS programming is
# complete and surface as ValueError("no healthy upstream"). Mirror the
# JWKS-fetch pattern in audittrace.auth so startup-time races self-heal
# instead of crashing the lifespan.
_CHROMADB_CONNECT_RETRIES = 3
_CHROMADB_CONNECT_BACKOFF_BASE = 2.0  # seconds — exponential: 2, 4, 8


class ChromaDBClient(Protocol):
    """Protocol for the async ChromaDB client abstraction."""

    async def get_or_create_collection(self, name: str, **kwargs: Any) -> Any: ...


class ChromaDBFactory(ABC):
    """Abstract factory for async ChromaDB client creation."""

    @abstractmethod
    async def get_client(self) -> ChromaDBClient:
        """Create and return an async ChromaDB client.

        Async because chromadb.AsyncHttpClient is a coroutine constructor
        (it performs the get_user_identity handshake on connect) — so Chroma
        I/O never blocks the event loop (PYTHON-ENGINEERING §3: network I/O →
        async).
        """


class MemoryChromaDBFactory(ChromaDBFactory):
    """In-memory ChromaDB (for testing).

    chromadb 1.x ships no async in-process client (only AsyncHttpClient for
    server mode), so this returns the sync EphemeralClient. Production
    memory-server always uses HTTPChromaDBFactory (async); this factory exists
    only for lightweight in-process tests that don't exercise the async
    collection path.
    """

    @log_call(logger=logger)
    async def get_client(self) -> ChromaDBClient:
        # Construction is cheap + sync; the async signature keeps the ABC
        # uniform with HTTPChromaDBFactory.
        return chromadb.EphemeralClient()  # type: ignore[return-value]


class HTTPChromaDBFactory(ChromaDBFactory):
    """Async HTTP-based ChromaDB (server mode) with optional token auth."""

    def __init__(self, url: str = "http://localhost:8000", token: str | None = None):
        self.url = url
        self.token = token

    @log_call(logger=logger)
    async def get_client(self) -> ChromaDBClient:
        # Accept both "http://host:port" and "host:port" forms.
        url = self.url
        if "://" in url:
            url = url.split("://", 1)[1]
        host, _, port = url.partition(":")
        kwargs: dict[str, Any] = {"host": host, "port": int(port or 8000)}
        if self.token:
            # ChromaDB 1.x TokenAuthenticationServerProvider expects
            # X-Chroma-Token header, not Authorization: Bearer.
            kwargs["headers"] = {"X-Chroma-Token": self.token}

        last_exc: Exception | None = None
        for attempt in range(_CHROMADB_CONNECT_RETRIES + 1):
            try:
                return await chromadb.AsyncHttpClient(**kwargs)  # type: ignore[return-value]
            except (ValueError, ConnectionError) as exc:
                last_exc = exc
                if attempt < _CHROMADB_CONNECT_RETRIES:
                    delay = _CHROMADB_CONNECT_BACKOFF_BASE ** (attempt + 1)
                    logger.warning(
                        "ChromaDB connect attempt %d/%d failed (%s), retrying in %.0fs",
                        attempt + 1,
                        _CHROMADB_CONNECT_RETRIES + 1,
                        exc,
                        delay,
                    )
                    await asyncio.sleep(delay)
        raise last_exc  # type: ignore[misc]


class MockChromaDBFactory(ChromaDBFactory):
    """Mock ChromaDB factory for unit testing.

    `get_client` returns a fresh `_MockChromaDBClient` each call so tests
    can rely on client identity (two calls → two distinct clients), while
    collections remain shared on the factory so state survives across
    clients within a single test.
    """

    def __init__(self) -> None:
        self.collections: dict[str, MockCollection] = {}
        self.call_count: int = 0

    @log_call(logger=logger)
    async def get_client(self) -> "_MockChromaDBClient":
        self.call_count += 1
        return _MockChromaDBClient(self)

    def _get_or_create_collection(self, name: str, **kwargs: Any) -> "MockCollection":
        if name not in self.collections:
            self.collections[name] = MockCollection(name)
        return self.collections[name]

    def reset(self) -> None:
        self.collections.clear()
        self.call_count = 0


class _MockChromaDBClient:
    """Thin client wrapper so each `get_client()` call returns a distinct object."""

    def __init__(self, factory: MockChromaDBFactory):
        self._factory = factory

    @log_call(logger=logger)
    async def get_or_create_collection(
        self, name: str, **kwargs: Any
    ) -> "MockCollection":
        return self._factory._get_or_create_collection(name, **kwargs)


class MockCollection:
    """Mock ChromaDB collection for testing."""

    def __init__(self, name: str):
        self.name = name
        self.data: list[dict[str, Any]] = []

    @log_call(logger=logger)
    async def add(
        self,
        ids: list[str] | None = None,
        documents: list[str] | None = None,
        metadatas: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> list[str]:
        """Insert new ids only, as ChromaDB does: a write to an EXISTING id is
        ignored (document and metadata unchanged)."""
        ids = self._unique(ids)
        documents = documents or []
        metadatas = metadatas or [{} for _ in ids]
        existing = {row["id"] for row in self.data}
        for i, doc_id in enumerate(ids):
            if doc_id in existing:
                continue
            self.data.append(
                {
                    "id": doc_id,
                    "document": documents[i] if i < len(documents) else None,
                    "metadata": metadatas[i] if i < len(metadatas) else {},
                }
            )
        return list(ids)

    @staticmethod
    def _unique(ids: list[str] | None) -> list[str]:
        """ChromaDB refuses a batch that names one id twice; nothing is written."""
        ids = ids or []
        if len(set(ids)) != len(ids):
            raise DuplicateIDError("Expected IDs to be unique")
        return ids

    @log_call(logger=logger)
    async def query(
        self,
        query_texts: list[str] | None = None,
        n_results: int = 5,
        where: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        rows = self.data
        if where:
            rows = [
                r
                for r in rows
                if all(r["metadata"].get(k) == v for k, v in where.items())
            ]
        rows = rows[:n_results]
        return {
            "ids": [[r["id"] for r in rows]],
            "documents": [[r["document"] for r in rows]],
            "metadatas": [[r["metadata"] for r in rows]],
            "distances": [[0.1] * len(rows)],
        }

    @log_call(logger=logger)
    async def get(
        self,
        ids: list[str] | None = None,
        where: dict[str, Any] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # Filter by ``ids`` if provided (matches ChromaDB's real API).
        rows = self.data
        if ids is not None:
            id_set = set(ids)
            rows = [r for r in rows if r["id"] in id_set]
        # ``where``/``limit``/``offset`` (backlog #15 residual, #375): the
        # real ChromaDB ``Collection.get`` supports a non-ranked, filtered,
        # paged listing — used by the recall-tool enumeration sorts
        # (recency/id) which need every candidate metadata field can rank
        # by, not just the vector-nearest window ``query`` returns.
        if where:
            rows = [
                r
                for r in rows
                if all(r["metadata"].get(k) == v for k, v in where.items())
            ]
        if offset:
            rows = rows[offset:]
        if limit is not None:
            rows = rows[:limit]
        return {
            "ids": [r["id"] for r in rows],
            "documents": [r["document"] for r in rows],
            "metadatas": [r["metadata"] for r in rows],
        }

    @log_call(logger=logger)
    async def upsert(
        self,
        ids: list[str] | None = None,
        documents: list[str] | None = None,
        metadatas: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        """Insert, or update in place, as ChromaDB does.

        On an EXISTING id the metadata is MERGED, not replaced: a key the
        caller leaves out keeps its old value, and a key set to ``None`` is
        removed. On a new id a ``None``-valued key is not stored. A document
        that is given replaces the old one; without one (omitted or ``None``)
        the old text is kept, and a new id stores ``None``.
        """
        ids = self._unique(ids)
        documents = documents or []
        metadatas = metadatas or [{} for _ in ids]
        for i, doc_id in enumerate(ids):
            doc = documents[i] if i < len(documents) else None
            meta = metadatas[i] if i < len(metadatas) else {}
            j = next(
                (n for n, row in enumerate(self.data) if row["id"] == doc_id), None
            )
            previous = {} if j is None else self.data[j]["metadata"]
            if doc is None and j is not None:
                doc = self.data[j]["document"]
            merged = {k: v for k, v in {**previous, **meta}.items() if v is not None}
            row = {"id": doc_id, "document": doc, "metadata": merged}
            if j is None:
                self.data.append(row)
            else:
                self.data[j] = row

    @log_call(logger=logger)
    async def delete(self, ids: list[str] | None = None, **kwargs: Any) -> None:
        if not ids:
            return
        id_set = set(ids)
        self.data = [r for r in self.data if r["id"] not in id_set]

    @log_call(logger=logger)
    async def count(self, where: dict[str, Any] | None = None, **kwargs: Any) -> int:
        if where:
            return sum(
                1
                for r in self.data
                if all(r["metadata"].get(k) == v for k, v in where.items())
            )
        return len(self.data)
