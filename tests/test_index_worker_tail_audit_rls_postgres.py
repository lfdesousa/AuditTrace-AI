"""#508 round 8 (r7 F1): the auto-index worker's removal audit on REAL Postgres.

The worker runs outside any request, so nothing binds the RLS identity for it.
On SQLite that is invisible; on Postgres migration 005's ``WITH CHECK`` refuses
the audit row. Here: the real ``IndexWorker`` + ``default_indexer``, the real
audit emitter and manifest service, as the NOBYPASSRLS application role.

Falsifiable: remove the identity binding from ``default_indexer`` -> the removal
has no audit row (and, the audit being written first, removes nothing).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest_asyncio
from sqlalchemy import create_engine, text

from audittrace import dependencies
from audittrace.config import get_settings
from audittrace.db.models import MemoryItem
from audittrace.db.rls import current_user_id, install_rls_listener, set_current_user_id
from audittrace.routes.memory_pdf import pipeline
from audittrace.services import index_worker
from audittrace.services.memory_manifest import MemoryManifestService
from tests.test_acl_ownership_rls import (
    _APP_ROLE,
    _app_session_factory,
    _drop_schema,
    _StaticPostgresFactory,
)
from tests.test_acl_write_path_rls import _build_acl_write_schema
from tests.test_corpus_publish_recall_e2e import _mock_nomic_embed  # noqa: F401
from tests.test_index_reindex_leftovers import _collection, _minio, _pdf, _rows

UPLOADER = "7b0c2a6e-2222-4c3d-9d0a-000000000508"
SCAN_ID = "scan-508"
KEY = f"episodic/papers/{SCAN_ID}/memo.pdf"
TEXTS = ("page one", "page two", "page three", "page four")


class _Rig:
    def __init__(self, schema: str, factory: Any, url: str, col: Any) -> None:
        self.schema = schema
        self.factory = factory
        self.col = col
        self.admin = create_engine(url)

    def admin_exec(self, statement: str) -> list[Any]:
        """Ground truth through the ADMIN connection (it bypasses RLS)."""
        with self.admin.begin() as conn:
            conn.execute(text(f'SET search_path TO "{self.schema}"'))
            result = conn.execute(text(statement))
            return [tuple(r) for r in result] if result.returns_rows else []

    def audit_rows(self) -> list[tuple[str, dict[str, Any]]]:
        rows = self.admin_exec(
            "SELECT user_id, error_detail FROM interactions ORDER BY id"
        )
        return [(user, json.loads(detail)) for user, detail in rows]

    def scan_row(self) -> tuple[bool, int]:
        """(marked indexed, failed attempts) of the scan's manifest row."""
        ((indexed, attempts),) = self.admin_exec(
            "SELECT indexed_at_ms IS NOT NULL, coalesce(index_attempts, 0) "
            f"FROM memory_items WHERE id = '{SCAN_ID}'"
        )
        return indexed, attempts

    async def pages(self) -> list[int]:
        return sorted(m["page"] for _, m in (await _rows(self.col)).values())

    async def run_worker(self, **over: Any) -> None:
        """One delivery of the scan's envelope through the real run loop, with
        no identity bound, as in the lifespan task."""
        self.admin_exec(
            f"UPDATE memory_items SET indexed_at_ms = NULL WHERE id = '{SCAN_ID}'"
        )
        set_current_user_id(None)
        queue: asyncio.Queue[index_worker.IndexRequestEnvelope] = asyncio.Queue()
        worker = index_worker.IndexWorker(
            settings=get_settings(), session_factory=self.factory, queue=queue
        )
        queue.put_nowait(
            index_worker.IndexRequestEnvelope(
                SCAN_ID, KEY, "ai_research_papers", UPLOADER, "trace-508"
            )
        )
        settings = get_settings().model_copy(update=over)
        chroma = SimpleNamespace(
            get_or_create_collection=AsyncMock(return_value=self.col)
        )
        with (
            patch.object(pipeline, "get_settings", lambda: settings),
            patch("audittrace.dependencies.get_chromadb", return_value=chroma),
            patch(
                "audittrace.routes.memory._get_minio_client",
                return_value=_minio(_pdf(*TEXTS)),
            ),
        ):
            task = asyncio.create_task(worker.run())
            try:
                await asyncio.wait_for(queue.join(), timeout=60)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


@pytest_asyncio.fixture
async def rig(shared_postgres_url: str, test_container: Any) -> AsyncIterator[_Rig]:
    schema = _build_acl_write_schema(shared_postgres_url)
    admin = create_engine(shared_postgres_url)
    with admin.begin() as conn:
        conn.execute(text(f'SET search_path TO "{schema}"'))
        # the schema helper only stubs this table; the worker needs the real one.
        conn.execute(text("DROP TABLE memory_items CASCADE"))
        MemoryItem.__table__.create(bind=conn)
        conn.execute(
            text(
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{schema}".memory_items '
                f"TO {_APP_ROLE}"
            )
        )
        conn.execute(
            text(
                "INSERT INTO memory_items (id, layer, key, title, size_bytes, "
                "created_at_ms, modified_at_ms, created_by_user_id, "
                "modified_by_user_id, scan_status, tier) VALUES (:id, 'episodic', "
                ":key, 'memo', 1, 1, 1, :user, :user, 'scanned_clean', 'corpus')"
            ),
            {"id": SCAN_ID, "key": f"s3://memory-shared/{KEY}", "user": UPLOADER},
        )
    admin.dispose()
    factory = _app_session_factory(shared_postgres_url, schema)
    install_rls_listener()
    dependencies.container = test_container
    test_container._instances["postgres_factory"] = _StaticPostgresFactory(factory)
    test_container._instances["memory_manifest"] = MemoryManifestService(factory)
    harness = _Rig(schema, factory, shared_postgres_url, await _collection())
    try:
        # fail closed: the worker must really be the NOBYPASSRLS role.
        async with factory() as session:
            role = await session.execute(
                text(
                    "SELECT current_user, rolbypassrls OR rolsuper FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            )
            assert tuple(role.one()) == (_APP_ROLE, False)
        yield harness
    finally:
        set_current_user_id(None)
        harness.admin.dispose()
        await factory.kw["bind"].dispose()
        _drop_schema(shared_postgres_url, schema)


async def test_the_workers_removal_is_audited_for_the_uploader(rig: _Rig) -> None:
    await rig.run_worker()
    assert (await rig.pages(), rig.scan_row(), rig.audit_rows()) == (
        [1, 2, 3, 4],
        (True, 0),
        [],
    )

    # "page three" is the only page whose text is over 10 bytes.
    await rig.run_worker(pdf_max_page_text_bytes=10)

    (intent_user, intent), (user, detail) = rig.audit_rows()
    assert intent_user == user == UPLOADER
    assert (intent["state"], detail["state"]) == ("removing", "removed")
    # the intent row claims no outcome (round 10); 'pending' fits the real column.
    assert rig.admin_exec("SELECT status FROM interactions ORDER BY id") == [
        ("pending",),
        ("success",),
    ]
    assert (detail["op"], detail["removed"], detail["tier"]) == ("delete", 1, "corpus")
    assert await rig.pages() == [1, 2, 4]
    assert rig.scan_row() == (True, 0)
    # the binding ends with the work.
    assert current_user_id() is None


async def test_a_refused_audit_row_keeps_the_chunks_and_fails_the_run(
    rig: _Rig,
) -> None:
    await rig.run_worker()
    rig.admin_exec(f"REVOKE INSERT ON interactions FROM {_APP_ROLE}")

    await rig.run_worker(pdf_max_page_text_bytes=10)

    assert await rig.pages() == [1, 2, 3, 4]
    assert rig.scan_row() == (False, 1)
    assert rig.audit_rows() == []
