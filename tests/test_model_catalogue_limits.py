"""I3 round 2: the four catalogue limits are fields of the request-limits runtime policy.

Operator rule 2026-12-30 (limits are runtime admin policy) and decision 2026-12-31. The
defaults are the numbers WU-C1 held as constants. A change is one audited admin ``PUT`` of
the request-limits policy; the size cap is read by every catalogue ``PUT``, the refresh
interval, the stale limit and the cold-start wait by the refresh loop and the checks.
No test waits on a wall clock.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.request_limits import policy as request_limits
from audittrace.services.request_limits.schema import BOUNDS, RequestLimitsSchema
from audittrace.services.request_limits.value import DEFAULTS
from audittrace.services.runtime_config import store
from audittrace.services.runtime_config.errors import SchemaError
from tests._evidence_rig import all_rows, bearer, identity
from tests._model_catalogue_rig import CatalogueObject, catalogue_on, limits_document
from tests._web_search_rig import sha256
from tests.test_model_catalogue import WAIT, document, entry, harness, ids_of

LIMITS_URL = "/system/request-limits/policy"
CATALOGUE_URL = "/system/models/catalogue"
ADMIN = "00000000-0000-4000-8000-0000000000c7"
SCOPE = "audittrace:admin"
DOC = document(entry("qwen", default=True))

SIZE = "model_catalogue_max_bytes"
REFRESH = "model_catalogue_refresh_seconds"
STALE = "model_catalogue_max_stale_seconds"
COLD = "model_catalogue_cold_wait_seconds"
#: The numbers WU-C1 held as constants, typed here as the contract, and the closed bounds.
OLD = {SIZE: 65536, REFRESH: 60, STALE: 3600, COLD: 5}
CLOSED = {SIZE: (1, 65536), REFRESH: (1, 3600), STALE: (1, 3600), COLD: (1, 60)}
#: What the cross rule (stale at least three times the refresh) leaves of each range.
REACHABLE = {SIZE: (1, 65536), REFRESH: (1, 1200), STALE: (3, 3600), COLD: (1, 60)}
TOO_SHORT = f"{STALE} is below three times {REFRESH}"


def test_the_defaults_and_bounds_of_the_four_fields() -> None:
    assert {name: getattr(DEFAULTS, name) for name in OLD} == OLD
    assert {name: BOUNDS[name] for name in OLD} == CLOSED


@pytest.mark.parametrize("name", list(CLOSED))
def test_each_end_of_the_bounds_is_accepted_and_one_past_is_refused(name: str) -> None:
    least, most = CLOSED[name]
    # keep the cross rule (stale at least three times the refresh) satisfied at both ends
    others = {STALE: {REFRESH: 1}, REFRESH: {STALE: 3600}}.get(name, {})
    for good in REACHABLE[name]:
        body = json.loads(limits_document(**{**others, name: good}))
        assert getattr(RequestLimitsSchema().parse(body), name) == good
    for bad in (least - 1, most + 1, True, "5"):
        body = json.loads(limits_document(**{**others, name: bad}))
        with pytest.raises(SchemaError):
            RequestLimitsSchema().parse(body)


@pytest.mark.parametrize(
    ("refresh", "stale"), [(60, 3600), (1200, 3600), (60, 180), (1, 3)]
)
def test_a_stale_limit_of_at_least_three_refreshes_is_valid(
    refresh: int, stale: int
) -> None:
    body = json.loads(limits_document(**{REFRESH: refresh, STALE: stale}))
    parsed = RequestLimitsSchema().parse(body)
    assert (
        parsed.model_catalogue_refresh_seconds,
        parsed.model_catalogue_max_stale_seconds,
    ) == (refresh, stale)


# ──────────────────────────── the refresh loop ───────────────────────────


async def test_the_refresh_loop_sleeps_the_interval_of_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks: list[float] = []
    go = asyncio.Event()
    seen = asyncio.Event()

    async def fake_sleep(seconds: float) -> None:
        ticks.append(seconds)
        seen.set()
        await go.wait()
        go.clear()

    async def next_tick() -> None:
        await asyncio.wait_for(seen.wait(), WAIT)
        seen.clear()

    monkeypatch.setattr(catalogue_module, "sleep", fake_sleep)
    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        async with cat.running():
            await next_tick()  # no policy stored: the default
            fake.limits = limits_document(**{REFRESH: 7})
            request_limits.READER.reset()  # what the policy PUT does on its replica
            go.set()
            await next_tick()
            fake.limits = limits_document(**{REFRESH: 11})
            request_limits.READER.reset()
            go.set()
            await next_tick()
    assert ticks == [60, 7, 11]


async def test_a_defect_in_the_policy_read_is_logged_and_the_catalogue_is_still_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken() -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(request_limits, "current", broken)
    with harness(monkeypatch, DOC) as (cat, _fake, _clock):
        with caplog.at_level("ERROR", logger=catalogue_module.__name__):
            await cat.check()
        assert ids_of(await cat.view()) == ["qwen"]
    assert any(r.exc_info for r in caplog.records)


# ──────────────────────────── the stale limit ────────────────────────────


@pytest.mark.parametrize("limit", [100, 3600])
async def test_the_stale_limit_of_the_policy_applies(
    limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, clock):
        fake.limits = limits_document(**{STALE: limit, REFRESH: 33})
        await cat.check()
        fake.data = ConnectionError("down")
        clock.now += limit
        await cat.check()
        assert ids_of(await cat.view()) == ["qwen"]  # exactly the limit: served
        clock.now += 1
        state = await cat.view()
    assert (state.catalogue, state.outcome) == (None, "stale")


# ──────────────────────────── the cold-start wait ────────────────────────


@pytest.mark.parametrize("stored", [None, 17])
async def test_the_cold_wait_of_the_policy_bounds_the_first_request(
    stored: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited: list[float | None] = []

    async def no_wait(tasks: Any, timeout: float | None = None) -> Any:
        waited.append(timeout)
        return set(), set(tasks)

    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        if stored is not None:
            fake.limits = limits_document(**{COLD: stored})
            await request_limits.current()
        monkeypatch.setattr(catalogue_module, "wait", no_wait)
        fake.hang = True
        state = await asyncio.wait_for(cat.view(), WAIT)
        fake.release.set()
        await cat.check()
    assert state.source == "seed_cold_start"
    assert waited == [stored or 5]


async def test_the_cold_wait_of_the_policy_is_when_a_check_counts_as_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, clock):
        fake.limits = limits_document(**{COLD: 40, STALE: 90, REFRESH: 30})
        await cat.check()
        clock.now += 91  # older than the stale limit, and nothing has failed
        fake.hang = True
        running = asyncio.create_task(cat.check())
        assert await asyncio.to_thread(fake.entered.wait, WAIT)
        clock.now += 30  # past the default 5, inside 40
        assert ids_of(await cat.view()) == ["qwen"]
        clock.now += 11
        assert (await cat.view()).catalogue is None
        fake.release.set()
        await running


# ──────────────────────────── the size cap, through the routes ───────────


NEW = {"version": 1, "models": [{"id": "new-model", "default": True}]}


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class Bucket:
    """The write seam of both admin routes."""

    def __init__(self, fake: CatalogueObject) -> None:
        self.fake = fake
        self.written: list[str] = []

    def __call__(self, key: str, data: bytes) -> str:
        self.written.append(key)
        if key == request_limits.POLICY_KEY:
            self.fake.limits = data
        else:
            self.fake.data = data
        return f'"{sha256(data)[:32]}"'


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch, app: Any
) -> Iterator[tuple[TestClient, Bucket]]:
    with catalogue_on(monkeypatch) as fake, TestClient(app) as client:
        bucket = Bucket(fake)
        monkeypatch.setattr(store, "write_object", bucket)
        yield client, bucket


def put(client: TestClient, url: str, body: bytes) -> Any:
    with identity(ADMIN, SCOPE):
        return client.put(url, content=body, headers=bearer(ADMIN))


def test_a_catalogue_put_reads_the_size_cap_of_the_policy_each_time(
    world: tuple[TestClient, Bucket],
) -> None:
    client, bucket = world
    size = len(canonical(NEW))
    assert (
        put(client, LIMITS_URL, limits_document(**{SIZE: size - 1})).status_code == 200
    )
    refused = put(client, CATALOGUE_URL, canonical(NEW))
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == "model_catalogue_invalid"
    assert bucket.written == [request_limits.POLICY_KEY]
    assert bucket.fake.data != canonical(NEW)
    assert put(client, LIMITS_URL, limits_document(**{SIZE: size})).status_code == 200
    assert put(client, CATALOGUE_URL, canonical(NEW)).status_code == 200
    assert bucket.fake.data == canonical(NEW)
    failed = [r for r in asyncio.run(all_rows()) if r.status == "failed"]
    assert [r.failure_class for r in failed] == ["model_catalogue_invalid"]


def test_a_cap_below_the_stored_document_does_not_take_it_down(
    world: tuple[TestClient, Bucket],
) -> None:
    client, _bucket = world
    assert put(client, LIMITS_URL, limits_document(**{SIZE: 1})).status_code == 200
    with identity(ADMIN, SCOPE):
        body = client.get(CATALOGUE_URL, headers=bearer(ADMIN)).json()
    assert (body["source"], body["outcome"]) == ("object", "valid")


REFUSED = {
    "size_zero": ({SIZE: 0}, f"{SIZE} is between 1 and 65536"),
    "size_over": ({SIZE: 65537}, f"{SIZE} is between 1 and 65536"),
    "refresh_zero": ({REFRESH: 0}, f"{REFRESH} is between 1 and 3600"),
    "refresh_over": ({REFRESH: 3601}, f"{REFRESH} is between 1 and 3600"),
    "stale_over": ({STALE: 3601}, f"{STALE} is between 1 and 3600"),
    "cold_zero": ({COLD: 0}, f"{COLD} is between 1 and 60"),
    "cold_over": ({COLD: 61}, f"{COLD} is between 1 and 60"),
    "cold_not_int": ({COLD: 1.5}, f"{COLD} is an integer"),
    "refresh_above_stale": ({REFRESH: 101, STALE: 100}, TOO_SHORT),
    "refresh_equals_stale": ({REFRESH: 3600, STALE: 3600}, TOO_SHORT),
    "one_past_third": ({REFRESH: 1201, STALE: 3600}, TOO_SHORT),
    "stale_one_short": ({REFRESH: 60, STALE: 179}, TOO_SHORT),
    "twice_the_refresh": ({REFRESH: 100, STALE: 200}, TOO_SHORT),
}


@pytest.mark.parametrize("case", list(REFUSED))
def test_an_invalid_catalogue_limit_is_refused_400_with_a_constant_message(
    case: str, world: tuple[TestClient, Bucket]
) -> None:
    client, bucket = world
    over, sentence = REFUSED[case]
    response = put(client, LIMITS_URL, limits_document(**over))
    assert response.status_code == 400
    assert response.json() == {
        "code": "request_limits_policy_invalid",
        "message": f"The request-limits policy document is not valid: {sentence}.",
    }
    assert bucket.written == []
    (row,) = asyncio.run(all_rows())
    assert (row.status, row.failure_class) == (
        "failed",
        "request_limits_policy_invalid",
    )
