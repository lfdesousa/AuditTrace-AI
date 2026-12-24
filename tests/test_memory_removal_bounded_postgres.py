"""#508 round 10: a removal of many chunks stays under asyncpg's argument limit.

asyncpg refuses a statement with more than 32767 arguments, and the manifest
asks for two keys (logical and owner) per chunk, so one query failed from 16384
chunks. Real Postgres, real ``MemoryManifestService``.

Falsifiable: send the keys of ``_fetch_rows`` or ``get_deleted_keys`` in one
statement again -> RED with asyncpg's argument-limit error.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from audittrace.db.models import MemoryItem
from audittrace.identity import UserContext
from audittrace.routes.memory_fold_tail import StaleTail
from audittrace.services.memory_manifest import (
    ManifestAuthorizationError,
    MemoryManifestService,
)

USER = "7b0c2a6e-4444-4c3d-9d0a-000000000508"
# Two keys per chunk and one for the layer: 16384 chunks is 32769 arguments.
OVER_THE_LIMIT = 16384
EMIT = "audittrace.routes.memory_fold_tail.emit_memory_audit_event"


def _user() -> UserContext:
    return UserContext(user_id=USER, username="curator", agent_type="test", scopes=())


def _logical(count: int = OVER_THE_LIMIT) -> list[str]:
    return [f"decisions/doc_{n:06d}" for n in range(count)]


@pytest_asyncio.fixture
async def manifest(shared_postgres_url: str) -> AsyncIterator[MemoryManifestService]:
    schema = f"bounded_{datetime.now().strftime('%H%M%S_%f')}"
    admin = create_engine(shared_postgres_url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(text(f'SET search_path TO "{schema}"'))
        MemoryItem.__table__.create(bind=conn)
    engine = create_async_engine(
        shared_postgres_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://"),
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        yield MemoryManifestService(
            async_sessionmaker(bind=engine, expire_on_commit=False)
        )
    finally:
        await engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


async def _seed(manifest: MemoryManifestService, *keys: str, **over: Any) -> None:
    now = int(time.time() * 1000)
    async with manifest._session_factory() as session:
        for key in keys:
            fields: dict[str, Any] = {
                "id": str(uuid.uuid4()),
                "layer": "semantic",
                "key": key,
                "title": None,
                "size_bytes": 1,
                "created_at_ms": now,
                "modified_at_ms": now,
                "created_by_user_id": USER,
                "modified_by_user_id": USER,
                "tier": "private",
            }
            fields.update(over)
            session.add(MemoryItem(**fields))
        await session.commit()


async def _deleted(manifest: MemoryManifestService) -> dict[str, bool]:
    """Stored key -> is it tombstoned."""
    async with manifest._session_factory() as session:
        rows = await session.execute(select(MemoryItem.key, MemoryItem.deleted_at_ms))
        return {key: at is not None for key, at in rows.all()}


def _spread() -> list[str]:
    """Owner keys from the start, the middle and the end of the sorted set."""
    logical = _logical()
    return [f"{USER}/{logical[n]}" for n in (0, 4999, 8192, 12000, -1)]


async def test_record_delete_many_over_the_argument_limit(
    manifest: MemoryManifestService,
) -> None:
    await _seed(manifest, *_spread(), f"{USER}/decisions/untouched")

    await manifest.record_delete_many("semantic", _logical(), USER)

    assert await _deleted(manifest) == {
        **dict.fromkeys(_spread(), True),
        f"{USER}/decisions/untouched": False,
    }


async def test_a_refusal_in_a_late_slice_tombstones_nothing(
    manifest: MemoryManifestService,
) -> None:
    """One transaction and one authorization pass, however many slices."""
    await _seed(manifest, *_spread())
    await _seed(manifest, _logical()[-2], tier="corpus")

    with pytest.raises(ManifestAuthorizationError):
        await manifest.record_delete_many("semantic", _logical(), USER)

    assert set((await _deleted(manifest)).values()) == {False}


async def test_get_deleted_keys_over_the_argument_limit(
    manifest: MemoryManifestService,
) -> None:
    keys = _logical(32768)
    dead = {keys[0], keys[20000], keys[-1]}
    await _seed(manifest, *dead, deleted_at_ms=1)
    await _seed(manifest, keys[1])

    assert await manifest.get_deleted_keys("semantic", keys) == dead


async def test_a_large_tail_drop_is_one_intent_and_one_outcome(
    manifest: MemoryManifestService,
) -> None:
    ids = [f"decisions_doc_{n:06d}" for n in range(OVER_THE_LIMIT)]
    tail = StaleTail("decisions", "doc.md", tuple((i, i) for i in ids))
    seeded = [f"{USER}/{tail.keys[n]}" for n in (0, -1)]
    await _seed(manifest, *seeded)
    collection = AsyncMock()

    with patch(EMIT, new=AsyncMock()) as emit:
        removed = await tail.drop(
            collection, manifest, _user(), "private", caller_can_write_shared=False
        )

    assert removed == OVER_THE_LIMIT
    assert [
        (c.kwargs["detail_extra"]["state"], c.kwargs["outcome"])
        for c in emit.await_args_list
    ] == [("removing", "pending"), ("removed", "success")]
    collection.delete.assert_awaited_once_with(ids=ids)
    assert await _deleted(manifest) == dict.fromkeys(seeded, True)
