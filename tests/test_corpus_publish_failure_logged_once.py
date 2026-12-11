"""S9 as restated by ADDENDUM-2 (gate r1 B1): an unexpected corpus-write error is logged ONCE, with its stack.

Destination: ``tests/test_corpus_publish_failure_logged_once.py``. The write stays in ``index_memory`` (base R2).
An error that no ``except`` arm of the route names reaches the existing ADR-033 handler
(``audittrace.server.unhandled_exception_handler``): one ERROR record with the stack, the 500 envelope with a
trace id, nothing written to disk. No new ``except``, no second log line, no new envelope.

Identity pin: the logged exception IS the object the write raised, so a swallowed, re-wrapped or replaced error
reddens the test. Neuters (ADDENDUM-2 section 2): swallow the error in the route; catch, log and re-raise it;
map it to another 5xx; replace the handler's ``logger.exception`` by ``pass``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SUB = "curator-sub"
OWN_KEY = f"{SUB}/episodic/programme-note.md"
BEARER = {"Authorization": "Bearer fake-token"}
HANDLER_LOGGER = "audittrace.server"
ENVELOPE = {
    "message": "An internal error occurred.",
    "type": "api_error",
    "param": None,
    "code": "internal_error",
    "status": 500,
    "operator_hint": "Grep memory-server logs in Loki with this trace_id; cross-reference Langfuse observations.",
    "user_facing_message": "Something went wrong. Please try again.",
}


@pytest.fixture(autouse=True)
def _mock_nomic_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "audittrace.routes.memory.embed_via_nomic",
        AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2, 0.3] for _ in texts]),
    )


@contextmanager
def _caller(scope: str, failure: Exception) -> Iterator[AsyncMock]:
    """A JWT caller ``SUB`` with *scope*; the collection's write raises *failure*. Yields the collection mock."""
    body = MagicMock()
    body.read.return_value = b"# Programme note\n\nShared text for every user.\n"
    body.__enter__.return_value = body
    minio = MagicMock()
    minio.get_object.return_value = body
    collection = AsyncMock()
    collection.get = AsyncMock(return_value={"ids": [], "metadatas": []})
    collection.upsert = AsyncMock(side_effect=failure)
    chroma = MagicMock()
    chroma.get_or_create_collection = AsyncMock(return_value=collection)
    chroma.list_collections = AsyncMock(return_value=[])
    with (
        patch("audittrace.auth.get_settings") as settings,
        patch("audittrace.auth._get_jwks_keys", return_value=["fake-key"]),
        patch(
            "audittrace.auth._decode_jwt_with_allowed_issuers",
            return_value={"sub": SUB, "scope": scope},
        ),
        patch("audittrace.routes.memory._get_minio_client", return_value=minio),
        patch("audittrace.routes.memory.get_chromadb", return_value=chroma),
    ):
        settings.return_value = MagicMock(auth_enabled=True, auth_required=True)
        yield collection


class _Collect(logging.Handler):
    """Keeps every record it is handed."""

    def __init__(self, records: list[logging.LogRecord]) -> None:
        super().__init__(level=logging.DEBUG)
        self._records = records

    def emit(self, record: logging.LogRecord) -> None:
        self._records.append(record)


def _loggers() -> list[logging.Logger]:
    named = [logging.getLogger(name) for name in list(logging.root.manager.loggerDict)]
    return [logging.getLogger(), *named]


@contextmanager
def _every_record() -> Iterator[list[logging.LogRecord]]:
    """Collect from the root logger and from every logger that does not propagate to it.

    Attached AFTER the app's lifespan has configured logging (the lifespan replaces the root handlers, so the
    ``caplog`` fixture sees nothing). The handler is removed on every exit path.
    """
    records: list[logging.LogRecord] = []
    handler = _Collect(records)
    with ExitStack() as stack:
        for target in [
            lg for lg in _loggers() if lg is logging.getLogger() or not lg.propagate
        ]:
            target.addHandler(handler)
            stack.callback(target.removeHandler, handler)
        yield records


def _file_handlers() -> list[str]:
    """Paths of every file a logging handler writes to (the test runner's own null device aside)."""
    handlers = [
        h
        for lg in _loggers()
        for h in lg.handlers
        if isinstance(h, logging.FileHandler)
    ]
    return sorted({h.baseFilename for h in handlers} - {os.path.abspath(os.devnull)})


def _post_and_check(
    app: FastAPI,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    params: dict[str, str],
) -> dict[str, Any]:
    """Force the write to raise, then assert the single log record, the envelope and the empty disk."""
    failure = RuntimeError("the corpus write broke for this test")
    monkeypatch.chdir(tmp_path)
    with (
        _caller(scope, failure) as collection,
        TestClient(app, raise_server_exceptions=False) as quiet,
        _every_record() as records,
    ):
        response = quiet.post("/memory/index", params=params, headers=BEARER)
        file_handlers = _file_handlers()
    assert collection.upsert.await_count == 1, "the forced failure was never reached"
    assert response.status_code == 500, response.text
    error = dict(response.json()["error"])
    trace_id = error.pop("trace_id")
    assert error == ENVELOPE
    assert isinstance(trace_id, str) and len(trace_id) == 32 and int(trace_id, 16) != 0
    errors = [r for r in records if r.levelno >= logging.ERROR]
    assert [(r.name, r.levelname) for r in errors] == [(HANDLER_LOGGER, "ERROR")]
    assert errors[0].exc_info is not None and errors[0].exc_info[1] is failure
    assert [r for r in records if r.exc_info and r is not errors[0]] == []
    assert sorted(p.name for p in tmp_path.rglob("*")) == []
    assert file_handlers == []
    written: dict[str, Any] = collection.upsert.call_args.kwargs
    return written


def test_unexpected_index_write_error_is_logged_once_with_its_stack(
    app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control (green before WU-C1): the existing path, private tier."""
    _post_and_check(
        app,
        tmp_path,
        monkeypatch,
        "memory:episodic:write",
        {"file": OWN_KEY, "collections": "decisions"},
    )


def test_publish_failure_is_logged_with_its_stack(
    app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S9: the same single record when the failing write is the CORPUS write of ``promote=corpus``."""
    written = _post_and_check(
        app,
        tmp_path,
        monkeypatch,
        "memory:episodic:write memory:corpus:decisions:write",
        {"file": OWN_KEY, "collections": "decisions", "promote": "corpus"},
    )
    assert {m["tier"] for m in written["metadatas"]} == {"corpus"}
