"""I3 WU-C1: the runtime model catalogue (schema and the layer over the shipped reader).

Spec: APERTUS-ENABLE-AND-SHOWCASE ADDENDUM-2 section 4, ADDENDUM-3 sections 2 and 5,
spec-gate r2 B1/S1. No test waits on a wall clock: the clock is replaced and a hanging
store is a ``threading.Event``. The ``wait_for`` bounds only stop a broken build from
hanging the run; nothing is asserted about elapsed time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.model_catalogue.schema import (
    CatalogueSchema,
    UpstreamNotSupportedError,
    seed_catalogue,
)
from audittrace.services.runtime_config import store
from audittrace.services.runtime_config.errors import SchemaError
from tests._model_catalogue_rig import CatalogueObject, forget_limits

WAIT = 30  # a hang guard only, never asserted on


def entry(model: str, **extra: Any) -> dict[str, Any]:
    return {"id": model, **extra}


def document(*entries: dict[str, Any], version: Any = 1) -> bytes:
    return json.dumps({"version": version, "models": list(entries)}).encode()


DOC = document(
    entry("qwen", default=True, label="Qwen", context_length=1000),
    entry("off", enabled=False),
    entry("apertus"),
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class HangingObject(CatalogueObject):
    """A store whose next checks block on ``release`` (never on a clock)."""

    def __init__(self, data: bytes | BaseException | None) -> None:
        super().__init__(data)
        self.hang = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def stat_object(self, key: str) -> str | None:
        if self.hang and key == catalogue_module.BUCKET_KEY:
            self.entered.set()
            assert self.release.wait(WAIT), "the test never released the store"
        return super().stat_object(key)


@contextlib.contextmanager
def harness(
    monkeypatch: pytest.MonkeyPatch,
    data: bytes | BaseException | None,
    seed: tuple[str, ...] = ("seeded",),
) -> Iterator[tuple[Any, HangingObject, Clock]]:
    fake = HangingObject(data)
    clock = Clock()
    monkeypatch.setattr(store, "stat_object", fake.stat_object)
    monkeypatch.setattr(store, "read_object", fake.read_object)
    monkeypatch.setattr(catalogue_module, "clock", clock)
    built = catalogue_module.new_catalogue(lambda: seed_catalogue(seed))
    forget_limits()
    with contextlib.ExitStack() as stack:
        stack.callback(forget_limits)
        stack.callback(fake.release.set)  # a hung thread never outlives the test
        yield built, fake, clock


def ids_of(state: Any) -> list[str]:
    assert state.catalogue is not None, state
    return [e.id for e in state.catalogue.listed()]


# ──────────────────────────── the document ───────────────────────────────


class TestTheSchema:
    def test_a_valid_document_lists_enabled_default_first_in_document_order(
        self,
    ) -> None:
        parsed = CatalogueSchema().parse(
            json.loads(
                document(
                    entry("a"), entry("b", default=True), entry("c", enabled=False)
                )
            )
        )
        assert [e.id for e in parsed.listed()] == ["b", "a"]
        assert parsed.default_id == "b"

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param([], id="not-an-object"),
            pytest.param({"version": 1}, id="no-models"),
            pytest.param({"models": [entry("a", default=True)]}, id="no-version"),
            pytest.param(
                {"version": 2, "models": [entry("a", default=True)]}, id="version-2"
            ),
            pytest.param(
                {"version": True, "models": [entry("a", default=True)]},
                id="version-bool",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default=True)], "x": 1},
                id="unknown-top-key",
            ),
            pytest.param({"version": 1, "models": "a"}, id="models-not-a-list"),
            pytest.param({"version": 1, "models": []}, id="no-entry"),
            pytest.param(
                {
                    "version": 1,
                    "models": [entry("m0", default=True)]
                    + [entry(f"m{i}") for i in range(1, 65)],
                },
                id="more-than-64",
            ),
            pytest.param({"version": 1, "models": ["a"]}, id="entry-not-an-object"),
            pytest.param({"version": 1, "models": [{"default": True}]}, id="no-id"),
            pytest.param(
                {"version": 1, "models": [entry("", default=True)]}, id="empty-id"
            ),
            pytest.param(
                {"version": 1, "models": [entry(" a", default=True)]}, id="untrimmed-id"
            ),
            pytest.param(
                {"version": 1, "models": [entry("a\nb", default=True)]},
                id="control-char-id",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a\ud800", default=True)]},
                id="surrogate-id",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a" * 201, default=True)]}, id="id-201"
            ),
            pytest.param(
                {"version": 1, "models": [entry(7, default=True)]}, id="id-not-str"
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default=True), entry("a")]},
                id="duplicate",
            ),
            pytest.param({"version": 1, "models": [entry("a")]}, id="no-default"),
            pytest.param(
                {
                    "version": 1,
                    "models": [entry("a", default=True), entry("b", default=True)],
                },
                id="two-defaults",
            ),
            pytest.param(
                {
                    "version": 1,
                    "models": [entry("a", default=True, enabled=False), entry("b")],
                },
                id="default-disabled",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default="yes")]},
                id="default-not-bool",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default=True, enabled=1)]},
                id="enabled-not-bool",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default=True, context_length=0)]},
                id="context-zero",
            ),
            pytest.param(
                {
                    "version": 1,
                    "models": [entry("a", default=True, context_length=True)],
                },
                id="context-bool",
            ),
            pytest.param(
                {
                    "version": 1,
                    "models": [entry("a", default=True, context_length="1")],
                },
                id="context-str",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default=True, label=3)]},
                id="label-not-str",
            ),
            pytest.param(
                {"version": 1, "models": [entry("a", default=True, extra=1)]},
                id="unknown-entry-key",
            ),
        ],
    )
    def test_each_rule_refuses(self, raw: Any) -> None:
        with pytest.raises(SchemaError) as caught:
            CatalogueSchema().parse(raw)
        assert not isinstance(caught.value, UpstreamNotSupportedError)

    def test_the_reserved_upstream_field_is_refused_by_name(self) -> None:
        raw = {
            "version": 1,
            "models": [entry("a", default=True, upstream={"base_url": "http://x/v1"})],
        }
        with pytest.raises(UpstreamNotSupportedError):
            CatalogueSchema().parse(raw)

    def test_the_seed_names_the_first_id_as_default_all_enabled(self) -> None:
        seeded = seed_catalogue(("b", "a"))
        assert seeded is not None
        assert seeded.default_id == "b"
        assert [e.id for e in seeded.listed()] == ["b", "a"]
        assert seed_catalogue(()) is None

    def test_the_design_values(self) -> None:
        assert catalogue_module.BUCKET_KEY == "policy/models/catalogue.json"
        assert not {"MAX_BYTES", "REFRESH_S", "MAX_STALE_S", "COLD_WAIT_S"} & set(
            vars(catalogue_module)
        ), "the four limits are request-limits policy fields, not constants"
        assert catalogue_module.CATALOGUE.reader.key == catalogue_module.BUCKET_KEY


@pytest.mark.parametrize(
    "value",
    ["x", "", "APERTUS-NATIVE-V1", "apertus-native-v1 ", 1, True, None, [], {}],
    ids=repr,
)
async def test_unknown_dialect_value_is_invalid_schema(
    value: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The closed set is the normaliser's; anything else makes the WHOLE document invalid."""
    bad = document(entry("a", default=True, tool_call_dialect=value))
    with harness(monkeypatch, bad) as (cat, _fake, _clock):
        await cat.check()
        state = await cat.view()
    assert (state.catalogue, state.outcome) == (None, "invalid_schema")


def test_the_known_dialect_is_read_and_absent_means_off() -> None:
    parsed = CatalogueSchema().parse(
        json.loads(
            document(
                entry("a", default=True, tool_call_dialect="apertus-native-v1"),
                entry("b"),
            )
        )
    )
    assert [e.tool_call_dialect for e in parsed.entries] == ["apertus-native-v1", None]
    seeded = seed_catalogue(("a",))
    assert seeded is not None and seeded.entries[0].tool_call_dialect is None


# ──────────────────────────── the states ─────────────────────────────────


async def test_a_valid_document_is_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    with harness(monkeypatch, DOC) as (cat, _fake, _clock):
        await cat.check()
        state = await cat.view()
    assert (state.source, state.outcome) == ("object", "valid")
    assert ids_of(state) == ["qwen", "apertus"]
    assert state.sha256 is not None


async def test_missing_object_serves_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    with harness(monkeypatch, None) as (cat, _fake, _clock):
        await cat.check()
        state = await cat.view()
    assert (state.source, state.outcome, ids_of(state)) == (
        "seed",
        "missing",
        ["seeded"],
    )


async def test_missing_object_with_an_empty_seed_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, None, seed=()) as (cat, _fake, _clock):
        await cat.check()
        state = await cat.view()
    assert state.catalogue is None


async def test_missing_then_store_failure_serves_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, None) as (cat, fake, clock):
        await cat.check()
        fake.data = ConnectionError("down")
        clock.now += 61
        await cat.check()
        state = await cat.view()
        assert (state.source, ids_of(state)) == ("seed", ["seeded"])
        clock.now += 2900  # ~3000 s after the last success: still served
        await cat.check()
        assert ids_of(await cat.view()) == ["seeded"]


async def test_cold_start_store_down_serves_seed_named_cold_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with harness(monkeypatch, ConnectionError("down")) as (cat, _fake, clock):
        with caplog.at_level("WARNING", logger=catalogue_module.__name__):
            await cat.check()
            clock.now += 10_000  # no limit before the first successful check
            await cat.check()
        state = await cat.view()
    assert (state.source, ids_of(state)) == ("seed_cold_start", ["seeded"])
    failed = [r for r in caplog.records if r.name == catalogue_module.__name__]
    assert len(failed) == 2  # one WARNING on every failed check


async def test_cold_start_then_store_back_serves_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, ConnectionError("down")) as (cat, fake, clock):
        await cat.check()
        assert (await cat.view()).source == "seed_cold_start"
        fake.data = DOC
        clock.now += 60
        await cat.check()
        state = await cat.view()
    assert (state.source, ids_of(state)) == ("object", ["qwen", "apertus"])


async def test_past_stale_limit_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, clock):
        await cat.check()
        fake.data = ConnectionError("down")
        clock.now += 3600
        await cat.check()
        assert (await cat.view()).source == "object"  # exactly the limit: served
        clock.now += 1
        state = await cat.view()
    assert (state.catalogue, state.source, state.outcome) == (None, "none", "stale")


async def test_the_seed_ages_past_the_limit_like_a_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, None) as (cat, fake, clock):
        await cat.check()
        fake.data = ConnectionError("down")
        clock.now += 3601
        await cat.check()
        assert (await cat.view()).catalogue is None


async def test_invalid_document_read_is_unavailable_even_with_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad, outcome in (
        (b"{", "invalid_json"),
        (document(entry("a")), "invalid_schema"),
        (b" " * 65537, "too_large"),
    ):
        with harness(monkeypatch, bad) as (cat, fake, clock):
            await cat.check()
            state = await cat.view()
            assert (state.catalogue, state.outcome) == (None, outcome)
            fake.data = ConnectionError("down")
            clock.now += 61
            await cat.check()
            assert (await cat.view()).catalogue is None


async def test_idle_past_stale_limit_with_healthy_store_is_not_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, _fake, clock):
        await cat.check()
        clock.now += 3700  # no request and no check in between
        state = await cat.view()
    assert (state.source, ids_of(state)) == ("object", ["qwen", "apertus"])


async def test_held_state_answers_while_store_check_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        await cat.check()
        fake.hang = True
        running = asyncio.create_task(cat.check())
        assert await asyncio.to_thread(fake.entered.wait, WAIT)
        state = await asyncio.wait_for(cat.view(), WAIT)
        assert state.source == "object"
        assert not running.done()
        fake.release.set()
        await running


async def test_a_hanging_check_past_the_stale_limit_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, clock):
        await cat.check()
        fake.hang = True
        running = asyncio.create_task(cat.check())
        assert await asyncio.to_thread(fake.entered.wait, WAIT)
        clock.now += 3601
        assert (await cat.view()).catalogue is None
        fake.release.set()
        await running
        assert (await cat.view()).source == "object"  # the check came back


async def test_one_refresh_in_flight_for_many_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        fake.hang = True
        callers = [asyncio.create_task(cat.view()) for _ in range(5)]
        assert await asyncio.to_thread(fake.entered.wait, WAIT)
        fake.release.set()
        states = await asyncio.wait_for(asyncio.gather(*callers), WAIT)
    assert [s.source for s in states] == ["object"] * 5
    assert fake.stats == 1


async def test_a_leaving_caller_does_not_cancel_the_shared_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        fake.hang = True
        first = asyncio.create_task(cat.view())
        second = asyncio.create_task(cat.view())
        assert await asyncio.to_thread(fake.entered.wait, WAIT)
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        fake.release.set()
        state = await asyncio.wait_for(second, WAIT)
    assert state.source == "object"


async def test_a_cold_caller_waits_a_bounded_time_then_gets_the_cold_start_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_wait(tasks: Any, timeout: float | None = None) -> Any:
        if timeout is None:
            return await asyncio.wait(tasks)
        return set(), set(tasks)

    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        monkeypatch.setattr(catalogue_module, "wait", no_wait)
        fake.hang = True
        state = await asyncio.wait_for(cat.view(), WAIT)
        assert (state.source, ids_of(state)) == ("seed_cold_start", ["seeded"])
        fake.release.set()
        await cat.check()
        assert (await cat.view()).source == "object"


async def test_refresh_runs_without_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task refreshes by itself: nobody calls ``view`` and the object changes."""
    ticks: list[float] = []
    go = asyncio.Event()
    seen = asyncio.Event()

    async def fake_sleep(seconds: float) -> None:
        ticks.append(seconds)
        seen.set()
        await go.wait()
        go.clear()

    monkeypatch.setattr(catalogue_module, "sleep", fake_sleep)
    with harness(monkeypatch, None) as (cat, fake, _clock):
        async with cat.running():
            await asyncio.wait_for(seen.wait(), WAIT)
            seen.clear()
            assert (await cat.view()).source == "seed"
            fake.data = DOC
            go.set()
            await asyncio.wait_for(seen.wait(), WAIT)
            assert (await cat.view()).source == "object"
    assert ticks == [60, 60]


async def test_refresh_task_cancelled_at_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with harness(monkeypatch, DOC) as (cat, fake, _clock):
        fake.hang = True
        async with cat.running():
            assert await asyncio.to_thread(fake.entered.wait, WAIT)
            tasks = [
                t for t in asyncio.all_tasks() if "model-catalogue" in t.get_name()
            ]
            assert len(tasks) == 2  # the loop and its one check
        assert [t for t in tasks if not t.done()] == []
        fake.release.set()


async def test_a_bug_in_a_check_is_logged_and_the_loop_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with harness(monkeypatch, DOC) as (cat, _fake, _clock):

        async def broken() -> Any:
            raise RuntimeError("bug")

        monkeypatch.setattr(cat.reader, "current", broken)
        with caplog.at_level("ERROR", logger=catalogue_module.__name__):
            await cat.check()
        assert (await cat.view()).source == "seed_cold_start"
    assert any(r.exc_info for r in caplog.records)
