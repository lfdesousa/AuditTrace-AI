"""B6 WEB-SEARCH-AUDITED ADDENDUM-3, ruling A1 (operator, 2026-12-16): the read-policy write
path RECORDS BEFORE IT APPLIES. RED at a6bdfff7 (the route stores, resets, then records).

``PUT /system/web-search/read-policy`` writes its ``policy_change`` row first. The row says
what was REQUESTED (``requested``: outcome and sha256, with the old policy and the whole
document); it does not say "applied" and holds no ETag (the store has not been called yet).

* row refused -> nothing is stored, the reader is not reset, the answer is exactly 503
  ``web_search_policy_not_recorded``; ONE failed row is attempted, naming the requested
  sha256 (delta-1, advisory A3).
* store call fails after the row -> the reader is reset (the store's state is unknown), ONE
  failed row ``web_search_policy_store_failed`` naming the requested sha256, exactly 503.
* two PUTs in flight -> every stored document has its own row, written before its own store
  call started (the per-request order; no interleaving is forced by the test).
* a store failure is logged with ``logger.exception`` (message and stack) plus ``user_id``
  and ``trace_id``; the answer, the rows and ``error_detail`` hold no exception text.

Seams (module attributes the tests replace): ``runtime_config.store.write_object``,
``routes.web_search_policy._persist_interaction``, ``web_search.policy.READER.reset``.

Neuters (each alone MUST redden the named test; ADDENDUM-3 section 4 has the measured table):
* N1 call the store before the row -> ``test_the_row_is_written_before_the_store_is_called``
  and ``test_two_puts_in_flight_each_record_before_they_store``;
* N2 answer 200 (or store) when the row is refused ->
  ``test_a_refused_row_applies_nothing_and_is_exactly_503``;
* N3 drop the failed row of a refused row ->
  ``test_a_refused_first_row_leaves_one_failed_row``;
* N4a skip the reset after a failed store, N4b drop its failed row (or leave the store
  failure unhandled) -> ``test_a_store_failure_after_the_row_is_exactly_503_with_a_failed_row``;
* N5 name the request ``new`` again, or put an ETag in the row ->
  ``test_the_row_says_requested_and_holds_no_etag``;
* N6 add or rename a failure class -> ``test_the_failure_classes_are_a_closed_set``;
* N7 log the store failure without its stack (``logger.error``) ->
  ``test_a_store_failure_is_logged_with_its_stack_and_names_the_caller``.
"""

from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import pytest

from audittrace.integrity import verify_content_hash
from tests._evidence_rig import all_rows, bearer, identity
from tests._web_search_rig import sha256, world

ADMIN = "00000000-0000-4000-8000-0000000000c3"
POLICY_PATH = "/system/web-search/read-policy"
ROUTE = "audittrace.routes.web_search_policy"
ALL = {"schema": 1, "read_pages": True, "hosts": ["*"]}
OFF = {"schema": 1, "read_pages": False, "hosts": []}
NOT_RECORDED = {
    "error": {
        "message": "The read policy change could not be recorded, so it was not applied.",
        "type": "api_error",
        "param": None,
        "code": "web_search_policy_not_recorded",
        "status": 503,
    }
}
STORE_FAILED = {
    "error": {
        "message": (
            "The read policy change was recorded, but the store did not confirm it. "
            "Read the policy in force before you retry."
        ),
        "type": "api_error",
        "param": None,
        "code": "web_search_policy_store_failed",
        "status": 503,
    }
}


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def put(client: Any, body: Any) -> Any:
    with identity(ADMIN, "audittrace:admin"):
        return client.put(POLICY_PATH, json=body, headers=bearer(ADMIN))


class Seams:
    """The three seams, recording the ORDER of what the route does."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.written: list[bytes] = []
        self.refuse_rows = 0
        self.refuse_calls: set[int] = set()
        self.row_calls = 0
        self.store_error: BaseException | None = None


@contextmanager
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    route = importlib.import_module(ROUTE)
    store = importlib.import_module("audittrace.services.runtime_config.store")
    policy = importlib.import_module("audittrace.services.web_search.policy")
    state = Seams()
    real_row = route._persist_interaction
    real_reset = policy.READER.reset

    async def row(*args: Any, **kwargs: Any) -> int | None:
        record = json.loads(kwargs.get("web_search") or "{}")
        state.events.append(("row", record.get("requested", {}).get("sha256")))
        call = state.row_calls
        state.row_calls += 1
        if call in state.refuse_calls:
            return None
        if state.refuse_rows:
            state.refuse_rows -= 1
            return None
        stored: int | None = await real_row(*args, **kwargs)
        return stored

    def write_object(key: str, data: bytes) -> str:
        state.events.append(("store", sha256(data)))
        if state.store_error is not None:
            raise state.store_error
        state.written.append(data)
        return '"new-etag"'

    def reset() -> None:
        state.events.append(("reset", None))
        real_reset()

    monkeypatch.setattr(route, "_persist_interaction", row)
    monkeypatch.setattr(store, "write_object", write_object)
    monkeypatch.setattr(policy.READER, "reset", reset)
    yield state


def kinds(state: Seams) -> list[str]:
    return [kind for kind, _ in state.events]


class TestRecordBeforeApply:
    async def test_the_row_is_written_before_the_store_is_called(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch), seams(monkeypatch) as state:
            response = put(client, ALL)
        assert response.status_code == 200, response.text
        assert state.events == [
            ("row", sha256(canonical(ALL))),
            ("store", sha256(canonical(ALL))),
            ("reset", None),
        ]

    async def test_the_row_says_requested_and_holds_no_etag(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch) as web, seams(monkeypatch) as state:
            old_sha = sha256(web.policy.data)
            response = put(client, ALL)
        (data,) = state.written
        assert data == canonical(ALL)
        # the answer is unchanged: the ETag is known by now and belongs to the answer
        assert response.json() == {
            "outcome": "all",
            "sha256": sha256(data),
            "etag": '"new-etag"',
            "previous_sha256": old_sha,
        }
        (row,) = await all_rows()
        assert (row.event_class, row.status, row.failure_class, row.user_id) == (
            "policy_change",
            "success",
            None,
            ADMIN,
        )
        assert json.loads(row.web_search) == {
            "version": 1,
            "kind": "policy_change",
            "old": {"outcome": "listed", "sha256": old_sha},
            "requested": {"outcome": "all", "sha256": sha256(data)},
            "document": ALL,
        }
        assert "etag" not in row.web_search
        assert verify_content_hash(row) is True

    async def test_a_refused_row_applies_nothing_and_is_exactly_503(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch), seams(monkeypatch) as state:
            state.refuse_rows = 99
            response = put(client, ALL)
        assert response.status_code == 503
        assert response.json() == NOT_RECORDED
        assert state.written == []
        assert "store" not in kinds(state) and "reset" not in kinds(state)
        assert await all_rows() == []

    async def test_a_refused_first_row_leaves_one_failed_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch), seams(monkeypatch) as state:
            state.refuse_rows = 1
            response = put(client, ALL)
        assert response.status_code == 503 and response.json() == NOT_RECORDED
        assert state.written == [] and "store" not in kinds(state)
        (row,) = await all_rows()
        assert (row.event_class, row.status, row.failure_class) == (
            "policy_change",
            "failed",
            "web_search_policy_not_recorded",
        )
        # the failed row names the document that was refused (never the document itself)
        assert json.loads(row.web_search) == {
            "version": 1,
            "kind": "policy_change",
            "requested": {"outcome": "all", "sha256": sha256(canonical(ALL))},
        }
        assert row.user_id == ADMIN and verify_content_hash(row) is True

    async def test_a_store_failure_after_the_row_is_exactly_503_with_a_failed_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch) as web, seams(monkeypatch) as state:
            old_sha = sha256(web.policy.data)
            state.store_error = ConnectionError("store down")
            response = put(client, ALL)
        assert response.status_code == 503
        assert response.json() == STORE_FAILED
        assert "store down" not in response.text
        requested = {"outcome": "all", "sha256": sha256(canonical(ALL))}
        assert kinds(state) == ["row", "store", "reset", "row"]
        first, second = sorted(await all_rows(), key=lambda r: r.id)
        assert (first.status, json.loads(first.web_search)) == (
            "success",
            {
                "version": 1,
                "kind": "policy_change",
                "old": {"outcome": "listed", "sha256": old_sha},
                "requested": requested,
                "document": ALL,
            },
        )
        assert (second.event_class, second.status, second.failure_class) == (
            "policy_change",
            "failed",
            "web_search_policy_store_failed",
        )
        assert json.loads(second.web_search) == {
            "version": 1,
            "kind": "policy_change",
            "requested": requested,
        }
        assert "store down" not in (second.error_detail or "")
        assert (
            verify_content_hash(first) is True and verify_content_hash(second) is True
        )

    async def test_a_store_failure_whose_failed_row_is_refused_is_still_503(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The request row then stands alone: it never said "applied"."""
        with world(monkeypatch), seams(monkeypatch) as state:
            state.store_error = ConnectionError("store down")
            state.refuse_calls = {1}
            response = put(client, ALL)
        assert response.status_code == 503 and response.json() == STORE_FAILED
        assert kinds(state) == ["row", "store", "reset", "row"]
        (row,) = await all_rows()
        assert row.status == "success"
        assert json.loads(row.web_search)["requested"] == {
            "outcome": "all",
            "sha256": sha256(canonical(ALL)),
        }

    async def test_a_store_failure_is_logged_with_its_stack_and_names_the_caller(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Errors go to the logger WITH message and stack (operator rule of 2026-12-10); the
        answer, the rows and ``error_detail`` hold none of it."""
        caplog.set_level(logging.ERROR, logger=ROUTE)
        with world(monkeypatch), seams(monkeypatch) as state:
            state.store_error = ConnectionError("store down")
            response = put(client, ALL)
        assert response.status_code == 503 and "store down" not in response.text
        (record,) = [
            r for r in caplog.records if r.name == ROUTE and r.exc_info is not None
        ]
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
        assert record.exc_info[0] is ConnectionError
        assert "store down" in str(record.exc_info[1])
        assert getattr(record, "user_id", None) == ADMIN
        assert hasattr(record, "trace_id")
        for row in await all_rows():
            assert "store down" not in (row.error_detail or "")
            assert "store down" not in (row.web_search or "")

    async def test_two_puts_in_flight_each_record_before_they_store(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Per request, the row precedes the store. Two requests run on two threads; the
        test does NOT force an interleaving (it pins each request's own order, which is
        what holds under every interleaving)."""
        with world(monkeypatch), seams(monkeypatch) as state:
            with identity(ADMIN, "audittrace:admin"), ThreadPoolExecutor(2) as pool:
                answers = list(
                    pool.map(
                        lambda body: client.put(
                            POLICY_PATH, json=body, headers=bearer(ADMIN)
                        ),
                        [ALL, OFF],
                    )
                )
        assert [a.status_code for a in answers] == [200, 200]
        stores = [i for i, (kind, _) in enumerate(state.events) if kind == "store"]
        assert len(stores) == 2
        for at in stores:
            assert ("row", state.events[at][1]) in state.events[:at]
        rows = await all_rows()
        assert sorted(
            json.loads(r.web_search)["requested"]["sha256"] for r in rows
        ) == (sorted(sha256(canonical(doc)) for doc in (ALL, OFF)))

    def test_the_failure_classes_are_a_closed_set(self) -> None:
        route = importlib.import_module(ROUTE)
        assert route.FAILURE_CLASSES == frozenset(
            {
                "web_search_policy_invalid",
                "web_search_policy_not_recorded",
                "web_search_policy_store_failed",
                # ADDENDUM-4 section 2.2 supersedes "exactly the three codes"
                "web_search_engine_not_supported",
            }
        )
        # interactions.failure_class is String(32)
        assert max(len(name) for name in route.FAILURE_CLASSES) <= 32


class TestControls:
    """GREEN before and after: what ADDENDUM-3 does NOT change."""

    async def test_an_invalid_document_whose_failed_row_is_refused_is_still_400(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch), seams(monkeypatch) as state:
            state.refuse_rows = 99
            response = put(client, {"schema": 1, "read_pages": True, "hosts": "*"})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "web_search_policy_invalid"
        assert state.written == [] and "store" not in kinds(state)

    async def test_the_answer_of_a_stored_change_is_unchanged(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with world(monkeypatch) as web, seams(monkeypatch) as state:
            old_sha = sha256(web.policy.data)
            response = put(client, ALL)
        assert response.status_code == 200
        assert response.json() == {
            "outcome": "all",
            "sha256": sha256(state.written[0]),
            "etag": '"new-etag"',
            "previous_sha256": old_sha,
        }
