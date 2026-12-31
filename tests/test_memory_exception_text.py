"""No memory route answer carries exception text.

Every site that used to answer ``str(exc)`` (a 502 of a store failure) or
``...: {exc}`` (a 500 of an audit-write failure) is driven through its public
route with a REAL SQLAlchemy error: one that carries SQL text and a bound
value. Each test pins the exact status and the exact fixed sentence, checks
that neither the bound value nor the SQL is anywhere in the body, and checks
that the server log holds the exception with its stack.

Falsifiability: put ``str(exc)`` / ``{exc}`` back at a site and that site's
case goes red (the sentence differs and the marker is in the body); drop
``exc_info=exc`` and the log assertion goes red.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from audittrace import dependencies
from audittrace.routes import memory_fold_tail, memory_promote, memory_write_audit
from tests.memory_truncation_support_a1 import caller
from tests.test_memory_promote_route import _promote, _upload_session_doc

MARKER = f"bound-value-{uuid.uuid4().hex}"
SQL_TABLE = "no_such_audit_table"

WRITE_FAILED = "Memory-layer write failed"
DELETE_FAILED = "Memory-layer delete failed"
UNAUDITED = "memory audit-write failed — mutation not confirmed audited"
PROMOTE_UNAUDITED = "memory audit-write failed — promote not confirmed audited"
NOTHING_REMOVED = "memory audit-write failed — nothing was removed"

LOGGERS = ("audittrace.routes.memory_backend_errors",)


def database_error() -> SQLAlchemyError:
    """A real SQLAlchemy error: its text holds the statement and the value."""
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            connection.execute(
                text(f"INSERT INTO {SQL_TABLE} (v) VALUES (:v)"), {"v": MARKER}
            )
    except SQLAlchemyError as exc:
        assert MARKER in str(exc) and SQL_TABLE in str(exc)
        return exc
    finally:
        engine.dispose()
    raise AssertionError("the statement was expected to fail")


def store_error() -> RuntimeError:
    """What the file-layer services raise: the backend text inside the message."""
    cause = database_error()
    error = RuntimeError(f"S3EpisodicService.write('x.md') failed: {cause}")
    error.__cause__ = cause
    return error


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def logged() -> Iterator[_Records]:
    handler = _Records()
    loggers = [logging.getLogger(name) for name in LOGGERS]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield handler
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


def assert_refused(
    response: Any, status: int, detail: str, logged: _Records, error: BaseException
) -> None:
    assert response.status_code == status, response.text
    assert response.json() == {"detail": detail}
    for leak in (MARKER, SQL_TABLE, "INSERT", "sqlite", "sqlalchemy"):
        assert leak not in response.text
    hits = [
        r
        for r in logged.records
        if r.levelno == logging.ERROR and r.exc_info and r.exc_info[1] is error
    ]
    assert len(hits) == 1, [r.getMessage() for r in logged.records]
    assert hits[0].getMessage() == detail
    assert hits[0].exc_info is not None and hits[0].exc_info[2] is not None


def raised(error: BaseException) -> AsyncMock:
    return AsyncMock(side_effect=error)


def service(name: str) -> type:
    return type(dependencies.container._instances[name])


# ── 502: the file layers ─────────────────────────────────────────────────────


@pytest.mark.parametrize("layer", ["episodic", "procedural"])
class TestFileLayerStoreFailure:
    def test_create(self, client: TestClient, logged: _Records, layer: str) -> None:
        error = store_error()
        with patch.object(service(layer), "write", raised(error)):
            response = client.post(
                f"/memory/{layer}", json={"filename": "ADR-x.md", "content": "c"}
            )
        assert_refused(response, 502, WRITE_FAILED, logged, error)

    def test_update(self, client: TestClient, logged: _Records, layer: str) -> None:
        created = client.post(
            f"/memory/{layer}", json={"filename": "ADR-u.md", "content": "c"}
        )
        assert created.status_code == 200, created.text
        error = store_error()
        with patch.object(service(layer), "write", raised(error)):
            response = client.put(f"/memory/{layer}/ADR-u.md", json={"content": "d"})
        assert_refused(response, 502, WRITE_FAILED, logged, error)

    def test_hard_delete(
        self, client: TestClient, logged: _Records, layer: str
    ) -> None:
        created = client.post(
            f"/memory/{layer}", json={"filename": "ADR-d.md", "content": "c"}
        )
        assert created.status_code == 200, created.text
        error = store_error()
        with patch.object(service(layer), "delete", raised(error)):
            response = client.delete(f"/memory/{layer}/ADR-d.md?hard=true")
        assert_refused(response, 502, DELETE_FAILED, logged, error)

    def test_hard_delete_of_an_orphan_object(
        self, client: TestClient, logged: _Records, layer: str
    ) -> None:
        """``purge_own_orphan_object``: a file with no manifest row."""
        error = store_error()
        with patch.object(service(layer), "delete", raised(error)):
            response = client.delete(f"/memory/{layer}/ADR-orphan.md?hard=true")
        assert_refused(response, 502, DELETE_FAILED, logged, error)


# ── 502: the semantic layer ──────────────────────────────────────────────────

_DOC = {"collection": "decisions", "document_id": "doc-x", "text": "t"}


class TestSemanticStoreFailure:
    def test_create(self, client: TestClient, logged: _Records) -> None:
        error = database_error()
        with patch.object(service("semantic"), "upsert", raised(error)):
            response = client.post("/memory/semantic", json=_DOC)
        assert_refused(response, 502, WRITE_FAILED, logged, error)

    def test_update(self, client: TestClient, logged: _Records) -> None:
        assert client.post("/memory/semantic", json=_DOC).status_code == 200
        error = database_error()
        with patch.object(service("semantic"), "upsert", raised(error)):
            response = client.put(
                "/memory/semantic/decisions/doc-x", json={"text": "u"}
            )
        assert_refused(response, 502, WRITE_FAILED, logged, error)

    def test_hard_delete(self, client: TestClient, logged: _Records) -> None:
        assert client.post("/memory/semantic", json=_DOC).status_code == 200
        error = database_error()
        with patch.object(service("semantic"), "delete_document", raised(error)):
            response = client.delete("/memory/semantic/decisions/doc-x?hard=true")
        assert_refused(response, 502, DELETE_FAILED, logged, error)


# ── 502: promote ─────────────────────────────────────────────────────────────


class TestPromoteStoreFailure:
    def test_episodic_target(self, client: TestClient, logged: _Records) -> None:
        _upload_session_doc(client, sub="alice", filename="p-epi.txt")
        error = store_error()
        with patch.object(service("episodic"), "write", raised(error)):
            response = _promote(
                client,
                sub="alice",
                scope="memory:episodic:write",
                payload={"filename": "p-epi.txt"},
            )
        assert_refused(response, 502, WRITE_FAILED, logged, error)

    def test_semantic_target(self, client: TestClient, logged: _Records) -> None:
        _upload_session_doc(client, sub="alice", filename="p-sem.txt")
        error = database_error()
        with patch.object(service("semantic"), "upsert", raised(error)):
            response = _promote(
                client,
                sub="alice",
                scope="memory:semantic:write",
                payload={"filename": "p-sem.txt", "target_layer": "semantic"},
            )
        assert_refused(response, 502, WRITE_FAILED, logged, error)


# ── 500: the audit row cannot be written ─────────────────────────────────────


class TestAuditWriteFailure:
    def test_write_audit(self, client: TestClient, logged: _Records) -> None:
        error = database_error()
        with patch.object(memory_write_audit, "emit_memory_audit_event", raised(error)):
            response = client.post(
                "/memory/episodic", json={"filename": "ADR-a.md", "content": "c"}
            )
        assert_refused(response, 500, UNAUDITED, logged, error)

    def test_promote_audit(self, client: TestClient, logged: _Records) -> None:
        _upload_session_doc(client, sub="alice", filename="p-audit.txt")
        error = database_error()
        with patch.object(memory_promote, "emit_memory_audit_event", raised(error)):
            response = _promote(
                client,
                sub="alice",
                scope="memory:episodic:write",
                payload={"filename": "p-audit.txt"},
            )
        assert_refused(response, 500, PROMOTE_UNAUDITED, logged, error)

    def test_stale_tail_audit(self, logged: _Records) -> None:
        """The write-ahead record of a stale-tail removal cannot be written:
        nothing is removed and the 500 says only that. Called directly (the
        answer is this ``HTTPException``)."""
        error = database_error()
        collection = AsyncMock()
        tail = memory_fold_tail.StaleTail("decisions", "doc.md", (("d::0", "o__0"),))

        async def run() -> None:
            with patch.object(
                memory_fold_tail, "emit_memory_audit_event", raised(error)
            ):
                await tail.drop(
                    collection, None, caller(), "private", caller_can_write_shared=False
                )

        with pytest.raises(HTTPException) as refused:
            asyncio.run(run())

        assert refused.value.status_code == 500
        assert refused.value.detail == NOTHING_REMOVED
        hits = [r for r in logged.records if r.exc_info and r.exc_info[1] is error]
        assert len(hits) == 1
        assert hits[0].getMessage() == NOTHING_REMOVED
        collection.delete.assert_not_awaited()
