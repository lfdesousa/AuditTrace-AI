"""IR-1 ADDENDUM-5 -- the paths of the upstream gate, the BFF's limits and the policy write
that the behaviour tests do not reach."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from audittrace.routes import request_limits_policy as route
from audittrace.services.request_limits import policy
from bff import request_limits
from bff.forwarded_body import claim_body_place
from bff.upstream_busy_error import UpstreamBusyError
from bff.upstream_gate import UpstreamGate
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import USER
from tests.test_request_limits_policy import (  # noqa: F401 - store is a fixture
    DOCUMENT,
    ROUTE,
    Store,
    _install,
    store,
)


@pytest.fixture(autouse=True)
def _nothing_held() -> Iterator[None]:
    request_limits.reset_for_tests()
    policy.READER.reset()
    policy.HELD.reset()
    yield
    request_limits.reset_for_tests()
    policy.READER.reset()
    policy.HELD.reset()


def _one_place(acquire_seconds: int = 5) -> None:
    request_limits.adopt(
        dataclasses.replace(
            request_limits.DEFAULTS,
            upstream_max_connections=1,
            upstream_acquire_timeout_seconds=acquire_seconds,
        ),
        "a" * 64,
    )


async def _started(gate: UpstreamGate) -> asyncio.Task[None]:
    waiting = asyncio.create_task(gate.enter())
    await asyncio.sleep(0)
    return waiting


def test_a_waiter_gets_the_place_that_is_given_back() -> None:
    async def scenario() -> tuple[bool, bool, int]:
        _one_place()
        gate = UpstreamGate()
        await gate.enter()
        waiting = await _started(gate)
        before = waiting.done()
        gate.leave()
        await waiting
        return before, waiting.done(), gate.in_use

    assert asyncio.run(scenario()) == (False, True, 1)


def test_a_waiter_that_waited_too_long_is_refused_and_forgotten() -> None:
    async def scenario() -> int:
        _one_place(acquire_seconds=0)
        gate = UpstreamGate()
        await gate.enter()
        with pytest.raises(UpstreamBusyError):
            await gate.enter()
        gate.leave()
        await gate.enter()  # nothing stale is left in the queue
        return gate.in_use

    assert asyncio.run(scenario()) == 1


def test_a_cancelled_waiter_leaves_the_queue() -> None:
    async def scenario() -> int:
        _one_place()
        gate = UpstreamGate()
        await gate.enter()
        waiting = await _started(gate)
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
        assert not gate._waiters  # before any place is given back
        gate.leave()
        return gate.in_use

    assert asyncio.run(scenario()) == 0


def test_a_place_granted_to_a_cancelled_waiter_is_given_back() -> None:
    async def scenario() -> int:
        _one_place()
        gate = UpstreamGate()
        await gate.enter()
        waiting = await _started(gate)
        gate.leave()  # the place is now the waiter's ...
        waiting.cancel()  # ... which is cancelled before it runs
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
        return gate.in_use

    assert asyncio.run(scenario()) == 0


def test_a_raised_limit_does_not_grant_a_place_to_a_waiter_that_gave_up() -> None:
    async def scenario() -> tuple[int, int]:
        _one_place()
        gate = UpstreamGate()
        await gate.enter()
        first, second = await _started(gate), await _started(gate)
        first.cancel()  # still queued when the place is given back
        gate.leave()
        await second
        with contextlib.suppress(asyncio.CancelledError):
            await first
        return gate.in_use, len(gate._waiters)

    assert asyncio.run(scenario()) == (1, 0)


@pytest.mark.parametrize("document", [None, [], "limits", 7])
def test_limits_that_are_not_an_object_are_refused(document: Any) -> None:
    with pytest.raises(request_limits.RequestLimitsError, match="not an object"):
        request_limits.parse(document)


def test_a_request_with_no_claim_needs_none() -> None:
    claim_body_place(Request({"type": "http", "headers": []}), "a-user")


@pytest.mark.parametrize(
    ("headers", "scopes", "status"),
    [
        ([], {"audittrace:admin"}, 401),
        ([(b"authorization", b"Bearer x")], set(), 403),
    ],
)
def test_the_route_checks_the_administrator_itself(
    headers: list[tuple[bytes, bytes]], scopes: set[str], status: int
) -> None:
    """The second check behind the scope dependency."""

    class Caller:
        is_admin = False

        def __init__(self) -> None:
            self.scopes = scopes

    with pytest.raises(HTTPException) as refused:
        route._require_admin(Request({"type": "http", "headers": headers}), Caller())  # type: ignore[arg-type]
    assert refused.value.status_code == status


def test_a_write_the_store_did_not_confirm_is_503_and_leaves_a_failed_row(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, "missing")
    rows: list[tuple[str, str | None]] = []

    async def persist(*args: Any, **kwargs: Any) -> int | None:
        rows.append((kwargs["status"], kwargs["failure_class"]))
        return 1

    def write(key: str, data: bytes) -> str:
        raise OSError("the store is down")

    monkeypatch.setattr(route, "_persist_interaction", persist)
    monkeypatch.setattr(route.store, "write_object", write)
    with identity(USER, "audittrace:admin"):
        answer = client.put(ROUTE, json=DOCUMENT, headers=bearer(USER))
    assert (answer.status_code, answer.json()["code"]) == (
        503,
        "request_limits_policy_store_failed",
    )
    assert rows == [
        ("success", None),
        ("failed", "request_limits_policy_store_failed"),
    ]


@pytest.mark.parametrize(
    ("confirmed", "status"), [(True, 200), (False, 503)], ids=["stored", "unconfirmed"]
)
def test_a_put_is_in_force_on_the_same_replica_at_once(
    client: Any,
    store: Store,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    confirmed: bool,
    status: int,
) -> None:
    """Breaks if the replica that took the write keeps what it read before (the
    reader holds a read for 60 s; this clock does not move). A write the store
    did not confirm may have landed, so it is read again too."""

    async def persist(*args: Any, **kwargs: Any) -> int | None:
        return 1

    def write(key: str, data: bytes) -> str:
        store.put(data)
        if not confirmed:
            raise OSError("the answer was lost")
        return "etag"

    monkeypatch.setattr(route, "_persist_interaction", persist)
    monkeypatch.setattr(route.store, "write_object", write)
    with identity(USER, "audittrace:admin"):
        before = client.get(ROUTE, headers=bearer(USER)).json()
        put = client.put(
            ROUTE, json={**DOCUMENT, "image_max_files": 3}, headers=bearer(USER)
        )
        after = client.get(ROUTE, headers=bearer(USER)).json()
    assert (before["outcome"], put.status_code) == ("missing", status), put.text
    assert (after["outcome"], after["limits"]["image_max_files"]) == ("valid", 3)
