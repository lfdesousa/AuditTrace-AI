"""#508 round 10: a removal's write-ahead intent row has audit status ``pending``.

``status`` alone must never say ``success`` for a removal that has not happened.
The real tail drop, the real audit emitter and ``GET /interactions`` under a
token scoped ``audittrace:audit``.

Falsifiable: write the intent as ``success`` again -> the ``?status=success``
assertions go RED; refuse or drop the ``pending`` filter value -> the
``?status=pending`` assertions go RED; give a ``pending`` row the failure class
of a failed one -> the ``failure_class`` assertions go RED.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from audittrace.dependencies import get_postgres_factory
from audittrace.identity import UserContext
from audittrace.routes.memory_fold_tail import StaleTail
from audittrace.services import memory_audit
from audittrace.services.conversational import PostgresConversationalService
from audittrace.services.memory_audit import MEMORY_AUDIT_PROJECT
from tests._evidence_rig import get

SUB = "7b0c2a6e-3333-4c3d-9d0a-000000000508"
EMIT = "audittrace.routes.memory_fold_tail.emit_memory_audit_event"


def _user() -> UserContext:
    return UserContext(
        user_id=SUB,
        username="curator",
        agent_type="test",
        scopes=("audittrace:audit",),
    )


async def _drop(collection: Any) -> int:
    tail = StaleTail("decisions", "doc.md", (("decisions_doc_1", "decisions_doc_1"),))
    return await tail.drop(
        collection, None, _user(), "corpus", caller_can_write_shared=True
    )


def _rows(client: Any, **params: str) -> list[dict[str, Any]]:
    """The caller's removal rows, oldest first."""
    query = "&".join(f"{k}={v}" for k, v in params.items())
    r = get(client, f"/interactions?event_class=memory_access&{query}", SUB)
    assert r.status_code == 200
    return list(reversed(r.json()["interactions"]))


def _seen(rows: list[dict[str, Any]]) -> list[tuple[str, str, str | None]]:
    return [
        (json.loads(r["error_detail"])["state"], r["status"], r["failure_class"])
        for r in rows
    ]


INTENT = ("removing", "pending", None)
REMOVED = ("removed", "success", None)
FAILED = ("failed", "failed", "memory_access_failed")


async def test_a_failed_delete_leaves_no_success_row(client: Any) -> None:
    col = AsyncMock()
    col.delete.side_effect = RuntimeError("chroma")
    with pytest.raises(RuntimeError, match="chroma"):
        await _drop(col)

    assert _seen(_rows(client)) == [INTENT, FAILED]
    assert _rows(client, status="success") == []
    assert _seen(_rows(client, status="pending")) == [INTENT]
    assert _seen(_rows(client, status="failed")) == [FAILED]


async def test_a_working_delete_leaves_pending_then_success(client: Any) -> None:
    assert await _drop(AsyncMock()) == 1

    assert _seen(_rows(client)) == [INTENT, REMOVED]
    assert _seen(_rows(client, status="success")) == [REMOVED]
    assert _seen(_rows(client, status="pending")) == [INTENT]


def _refuse_second_record() -> Any:
    real = memory_audit.emit_memory_audit_event
    calls: list[str] = []

    async def emit(**kwargs: Any) -> None:
        calls.append(kwargs["detail_extra"]["state"])
        if len(calls) > 1:
            raise RuntimeError("audit down")
        await real(**kwargs)

    return patch(EMIT, emit)


@pytest.mark.parametrize(
    ("delete_error", "raised"),
    [(None, "outcome"), (RuntimeError("chroma"), "chroma")],
    ids=["outcome-refused", "failed-record-refused"],
)
async def test_a_lone_intent_row_is_pending(
    delete_error: Exception | None, raised: str, client: Any
) -> None:
    col = AsyncMock()
    col.delete.side_effect = delete_error
    with _refuse_second_record(), pytest.raises(Exception, match=raised):
        await _drop(col)

    assert _seen(_rows(client)) == [INTENT]
    assert _rows(client, status="success") == []


async def test_a_cancelled_delete_leaves_a_lone_pending_row(client: Any) -> None:
    col = AsyncMock()
    col.delete.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _drop(col)

    assert _seen(_rows(client)) == [INTENT]


async def test_a_pending_removal_is_not_recalled_as_a_session(client: Any) -> None:
    """A removal row carries no ``session_id``, so recall of sessions cannot
    present it as an answered turn."""
    col = AsyncMock()
    col.delete.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _drop(col)
    (row,) = _rows(client)

    service = PostgresConversationalService(
        get_postgres_factory().get_session_factory()
    )
    sessions = await service.load_sessions(_user(), MEMORY_AUDIT_PROJECT, 10)

    assert row["session_id"] is None
    assert sessions == []
