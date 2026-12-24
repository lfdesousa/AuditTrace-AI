"""#508 round 11: a document's chunks are read in bounded pages.

One ChromaDB ``get`` of more than 32766 rows fails ("too many SQL variables")
and costs the server memory per row, so a PDF with more stored chunks could not
be re-indexed: the old version stayed recallable. The engine here is a REAL
ChromaDB: the in-process one, or a throwaway server when
``PAGED_READ_CHROMA_URL`` names it (the chart's 1.5.7 in the evidence run; not
an ``AUDITTRACE_`` name, which conftest removes).

Falsifiable: a page size above the limit, a read that stops after the first
page, no second read from the last page down, or a swallowed page error, and the
named tests fail.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import chromadb
import pytest
import pytest_asyncio
from sqlalchemy import select

from audittrace.config import get_settings
from audittrace.db.models import MemoryItem
from audittrace.db.postgres import InMemoryPostgresFactory
from audittrace.routes import memory_fold_tail
from audittrace.services import index_worker
from audittrace.services.memory_chunk_ids import chunk_id
from audittrace.services.memory_keys import private_physical_id
from audittrace.services.memory_manifest import MemoryManifestService
from tests.test_corpus_publish_recall_e2e import (  # noqa: F401
    CURATOR,
    _mock_nomic_embed,
    _user,
)
from tests.test_index_reindex_leftovers import (
    PDF_COLLECTION,
    _collection,
    _index_pdf,
    _minio,
    _pdf,
    _rows,
)

KEY = "episodic/memo.pdf"
SOURCE = "memo.pdf"
#: the rows one get of ChromaDB 1.5.7 cannot return.
OVER_THE_LIMIT = 33_000
OTHER = "7b0c2a6e-4444-4c3d-9d0a-000000000508"
TAIL_EMIT = "audittrace.routes.memory_fold_tail.emit_memory_audit_event"
SCAN_ID = "scan-508-paged"


class _AsyncCollection:
    """Awaitable view of one real sync ``chromadb`` collection."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def get(self, **kw: Any) -> Any:
        return self.inner.get(**kw)

    async def upsert(self, **kw: Any) -> None:
        self.inner.upsert(**kw)

    async def delete(self, **kw: Any) -> None:
        self.inner.delete(**kw)


def _engine() -> Any:
    url = os.environ.get("PAGED_READ_CHROMA_URL")
    if not url:
        return chromadb.EphemeralClient()
    parts = urlsplit(url)
    return chromadb.HttpClient(host=parts.hostname, port=parts.port)


@pytest_asyncio.fixture(params=["mock", "real"])
async def any_collection(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    if request.param == "mock":
        yield await _collection()
        return
    client = _engine()
    name = f"paged_{uuid.uuid4().hex}"
    try:
        yield _AsyncCollection(
            client.create_collection(name=name, embedding_function=None)
        )
    finally:
        client.delete_collection(name)


@pytest_asyncio.fixture
async def real_collection() -> AsyncIterator[_AsyncCollection]:
    client = _engine()
    name = f"paged_{uuid.uuid4().hex}"
    try:
        yield _AsyncCollection(
            client.create_collection(name=name, embedding_function=None)
        )
    finally:
        client.delete_collection(name)


@pytest.fixture
def audit() -> Any:
    with patch(TAIL_EMIT, new=AsyncMock()) as emit:
        yield emit


def _row(
    page: int,
    chunk: int,
    *,
    owner: str = CURATOR,
    tier: str = "private",
    category: str = "episodic",
    legacy: bool = False,
) -> tuple[str, dict[str, Any]]:
    """One stored chunk of *SOURCE* as the PDF writer stores it."""
    lid = chunk_id(PDF_COLLECTION, f"{SOURCE}:p{page}", chunk)
    meta: dict[str, Any] = {
        "source_key": SOURCE,
        "page": page,
        "chunk": chunk,
        "category": category,
        "user_id": owner,
        "tier": tier,
        "document_hash": "old",
    }
    if tier == "private" and not legacy:
        meta["id_form"] = "lc9"
        return private_physical_id(_user(owner), lid), meta
    return lid, meta


async def _store(col: Any, rows: list[tuple[str, dict[str, Any]]]) -> None:
    for start in range(0, len(rows), 5000):
        batch = rows[start : start + 5000]
        await col.upsert(
            ids=[i for i, _ in batch],
            documents=["old text"] * len(batch),
            metadatas=[m for _, m in batch],
            embeddings=[[0.1, 0.2, 0.3]] * len(batch),
        )


async def _find(col: Any, tier: str = "private") -> memory_fold_tail.StaleTail:
    return await memory_fold_tail.find_document_rows(
        col,
        _user(CURATOR),
        tier,
        PDF_COLLECTION,
        SOURCE,
        source_key=SOURCE,
        category="episodic",
    )


def _page_size(size: int) -> Any:
    return patch.object(memory_fold_tail, "DOCUMENT_PAGE_SIZE", size)


class _Spy:
    """Wraps ``get``; runs *hook* before the call numbered *at* (from 1)."""

    def __init__(self, col: Any, at: int = 0, hook: Any = None) -> None:
        self.real, self.at, self.hook = col.get, at, hook
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if len(self.calls) == self.at:
            await self.hook()
        return await self.real(**kw)


# -- the limit ---------------------------------------------------------------


async def test_a_shorter_reindex_works_above_the_one_get_limit(
    real_collection: _AsyncCollection, audit: AsyncMock
) -> None:
    col = real_collection
    stored = [_row(n // 16 + 1, n % 16) for n in range(OVER_THE_LIMIT)]
    await _store(col, stored)
    # non-vacuous: this engine cannot return the document in one get.
    with pytest.raises(Exception, match="too many SQL variables"):
        await col.get(where={"source_key": SOURCE}, include=["metadatas"])

    written = await _index_pdf(
        col, KEY, _pdf("new one", "new two"), user_id=CURATOR, tier="private"
    )

    assert written == 2
    left = await col.get(include=["documents"])
    assert sorted(left["ids"]) == sorted([_row(1, 0)[0], _row(2, 0)[0]])
    assert sorted(left["documents"]) == ["new one", "new two"]
    assert [
        (c.kwargs["detail_extra"]["state"], c.kwargs["outcome"])
        for c in audit.await_args_list
    ] == [("removing", "pending"), ("removed", "success")]
    assert audit.await_args.kwargs["detail_extra"]["removed"] == OVER_THE_LIMIT - 2


# -- paged == unpaged --------------------------------------------------------


def _mixed() -> list[tuple[str, dict[str, Any]]]:
    """Rows of one source key: the caller's, and every kind a filter drops."""
    rows = [_row(p, c) for p in range(1, 6) for c in range(4)]
    rows += [_row(6, c, legacy=True) for c in range(3)]
    rows += [_row(p, 0, owner=OTHER) for p in range(1, 6)]
    rows += [_row(7, c, category="procedural") for c in range(3)]
    rows += [_row(8, c, tier="corpus") for c in range(3)]
    rows += [("claims-the-source", _row(9, 0)[1])]
    return rows


@pytest.mark.parametrize("size", [1, 4, 7, 35, 36])
@pytest.mark.parametrize("tier", ["private", "corpus"])
async def test_the_pages_equal_the_unpaged_read(
    tier: str, size: int, any_collection: Any
) -> None:
    rows = _mixed()
    assert len(rows) == 35  # so 35 is an exact page and 36 a short one.
    await _store(any_collection, rows)
    with _page_size(1000):
        whole = await _find(any_collection, tier)
    spy = _Spy(any_collection)

    with _page_size(size), patch.object(any_collection, "get", spy):
        paged = await _find(any_collection, tier)

    assert paged == whole
    assert len(whole.rows) == (23 if tier == "private" else 3)
    assert all(c["limit"] == size for c in spy.calls)
    assert all(c["where"] == {"source_key": SOURCE} for c in spy.calls)
    # one get is one snapshot: a document under the page size is read once.
    assert (len(spy.calls) == 1) == (size > len(rows))


async def test_the_page_is_well_under_the_limit() -> None:
    assert 0 < memory_fold_tail.DOCUMENT_PAGE_SIZE <= 32_766 // 4


async def test_a_delete_between_two_pages_hides_no_surviving_chunk(
    any_collection: Any,
) -> None:
    """Another owner's re-index of the same file name removes rows of the same
    ``source_key`` while this read is between pages."""
    others = [_row(p, 0, owner=OTHER) for p in range(1, 13)]
    mine = [_row(p, 0) for p in range(1, 31)]
    await _store(any_collection, others + mine)

    async def shrink() -> None:
        await any_collection.delete(ids=[i for i, _ in others])

    spy = _Spy(any_collection, at=3, hook=shrink)
    with _page_size(10), patch.object(any_collection, "get", spy):
        found = await _find(any_collection)

    assert {pid for _, pid in found.rows} == {i for i, _ in mine}


# -- a page error fails closed -----------------------------------------------


@pytest.mark.parametrize("failing", [1, 2, 5], ids=["first", "second", "going-down"])
async def test_a_failed_page_writes_and_removes_nothing(
    failing: int, audit: AsyncMock
) -> None:
    col = await _collection()
    await _store(col, [_row(p, 0) for p in range(1, 26)])
    before = await _rows(col)

    async def boom() -> None:
        raise RuntimeError("page down")

    spy = _Spy(col, at=failing, hook=boom)
    with (
        _page_size(10),
        patch.object(col, "get", spy),
        pytest.raises(RuntimeError, match="page down"),
    ):
        await _index_pdf(col, KEY, _pdf("new one"), user_id=CURATOR, tier="private")

    assert len(spy.calls) == failing
    assert await _rows(col) == before
    audit.assert_not_awaited()


async def test_the_worker_records_a_failed_page_and_leaves_the_scan_unindexed(
    test_container: Any, audit: AsyncMock
) -> None:
    factory = InMemoryPostgresFactory()
    await factory.create_schema()
    sessions = factory.get_session_factory()
    key = f"episodic/papers/{SCAN_ID}/{SOURCE}"
    async with sessions() as session:
        session.add(
            MemoryItem(
                id=SCAN_ID,
                layer="episodic",
                key=f"s3://memory-shared/{key}",
                title="memo",
                size_bytes=1,
                created_at_ms=1,
                modified_at_ms=1,
                created_by_user_id=CURATOR,
                modified_by_user_id=CURATOR,
                scan_status="scanned_clean",
                tier="corpus",
            )
        )
        await session.commit()
    col = await _collection()
    await col.upsert(
        ids=["kept"], documents=["old text"], metadatas=[{"source_key": "x"}]
    )
    before = await _rows(col)

    async def boom(**_: Any) -> Any:
        raise RuntimeError("page down")

    chroma = AsyncMock()
    chroma.get_or_create_collection.return_value = col
    queue: asyncio.Queue[index_worker.IndexRequestEnvelope] = asyncio.Queue()
    worker = index_worker.IndexWorker(
        settings=get_settings(), session_factory=sessions, queue=queue
    )
    queue.put_nowait(
        index_worker.IndexRequestEnvelope(
            SCAN_ID, key, PDF_COLLECTION, CURATOR, "trace-508"
        )
    )
    with (
        patch.object(col, "get", boom),
        patch("audittrace.dependencies.get_chromadb", return_value=chroma),
        patch(
            "audittrace.dependencies.get_memory_manifest_service",
            return_value=MemoryManifestService(sessions),
        ),
        patch(
            "audittrace.routes.memory._get_minio_client",
            return_value=_minio(_pdf("new one")),
        ),
    ):
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(queue.join(), timeout=60)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async with sessions() as session:
        row = (await session.execute(select(MemoryItem))).scalar_one()
    assert (row.indexed_at_ms, row.index_attempts) == (None, 1)
    assert await _rows(col) == before
    audit.assert_not_awaited()
