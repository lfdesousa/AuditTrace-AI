"""I3 round 4: every store read of the catalogue check ends at a deadline below the refresh.

Operator decision 2026-12-31 (review r2 G1): the deadline is half the refresh interval of the
request-limits policy, and the stale limit is at least three intervals. No test asserts
elapsed time: the clock is virtual, a deadline expires when the test moves the clock to it,
and a store that never answers is a ``threading.Event``. The one real socket test only
needs the read to END (its ``WAIT`` is a hang guard).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
from collections.abc import Iterator
from typing import Any

import pytest
import urllib3
from botocore.exceptions import ReadTimeoutError as BotoReadTimeoutError
from opentelemetry.sdk.trace import TracerProvider

from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.request_limits import policy as request_limits
from audittrace.services.request_limits.schema import RequestLimitsSchema
from audittrace.services.runtime_config import store
from audittrace.services.runtime_config.errors import SchemaError
from tests._model_catalogue_rig import (
    CatalogueObject,
    forget_limits,
    limits_document,
    settings_env,
)
from tests.test_model_catalogue import DOC, WAIT, Clock, ids_of

REFRESH = "model_catalogue_refresh_seconds"
STALE = "model_catalogue_max_stale_seconds"


class SilentStore(CatalogueObject):
    """A bucket in which the keys of ``silent`` never answer."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.silent: set[str] = set()
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()

    def stat_object(self, key: str) -> str | None:
        if key in self.silent:
            self.entered.release()
            assert self.release.wait(WAIT), "the test never released the store"
            raise ConnectionError("released")
        return super().stat_object(key)


class VirtualDeadlines:
    """Stands in for ``asyncio.timeout``: a deadline expires when the VIRTUAL clock
    reaches it."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.armed: list[tuple[float, float, asyncio.Timeout]] = []

    def __call__(self, seconds: float) -> asyncio.Timeout:
        timeout = asyncio.timeout(None)
        self.armed.append((self.clock.now + seconds, seconds, timeout))
        return timeout

    def advance(self, now: float) -> None:
        self.clock.now = now
        for due, _, timeout in self.armed:
            if due <= now and not timeout.expired():
                with contextlib.suppress(RuntimeError):  # that read already ended
                    timeout.reschedule(asyncio.get_running_loop().time())


@contextlib.contextmanager
def rig(
    monkeypatch: pytest.MonkeyPatch, **limits: int
) -> Iterator[tuple[Any, SilentStore, VirtualDeadlines]]:
    fake = SilentStore(DOC)
    if limits:
        fake.limits = limits_document(**limits)
    clock = Clock()
    deadlines = VirtualDeadlines(clock)
    monkeypatch.setattr(store, "stat_object", fake.stat_object)
    monkeypatch.setattr(store, "read_object", fake.read_object)
    monkeypatch.setattr(catalogue_module, "clock", clock)
    monkeypatch.setattr(catalogue_module, "deadline", deadlines, raising=False)
    built = catalogue_module.new_catalogue(lambda: None)
    forget_limits()
    with contextlib.ExitStack() as stack:
        stack.callback(forget_limits)
        stack.callback(fake.release.set)  # a silent thread never outlives the test
        yield built, fake, deadlines


async def entered(fake: SilentStore) -> None:
    assert await asyncio.to_thread(fake.entered.acquire, True, WAIT)


# ──────────────────────────── the deadline ───────────────────────────────


@pytest.mark.parametrize("refresh", [60, 100])
async def test_a_check_of_a_silent_store_ends_at_half_the_refresh_and_is_failed(
    refresh: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = TracerProvider()
    monkeypatch.setattr(
        catalogue_module, "tracer", provider.get_tracer("t"), raising=False
    )
    with rig(monkeypatch, **{REFRESH: refresh, STALE: 3600}) as (cat, fake, virtual):
        await cat.check()  # the policy is read: the interval is in force
        start = virtual.clock.now
        virtual.armed.clear()
        fake.silent = {catalogue_module.BUCKET_KEY}
        with caplog.at_level("WARNING", logger=catalogue_module.__name__):
            running = asyncio.create_task(cat.check())
            await entered(fake)
            assert [s for _, s, _ in virtual.armed] == [refresh / 2] * 2
            virtual.advance(start + refresh / 2 - 0.001)
            await asyncio.sleep(0)
            assert not running.done()
            virtual.advance(start + refresh / 2)
            await asyncio.wait_for(running, WAIT)
        assert cat._failed
        state = await cat.view()
    assert (state.source, ids_of(state)) == ("object", ["qwen", "apertus"])
    by_message = {r.getMessage(): r for r in caplog.records}
    late = by_message["model catalogue store read passed its deadline"]
    assert late.config_key == catalogue_module.BUCKET_KEY
    assert late.deadline_s == refresh / 2
    assert len(late.trace_id) == 32
    assert "model catalogue store check failed" in by_message


async def test_a_first_check_of_a_silent_store_is_the_cold_start_of_an_unreadable_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with rig(monkeypatch) as (cat, fake, virtual):
        fake.silent = {catalogue_module.BUCKET_KEY}
        running = asyncio.create_task(cat.check())
        await entered(fake)
        virtual.advance(virtual.clock.now + 30)
        await asyncio.wait_for(running, WAIT)
        state = await cat.view()
    assert (state.source, state.outcome) == ("none", "unreadable")


async def test_a_silent_policy_object_ends_at_the_deadline_and_the_catalogue_is_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with rig(monkeypatch) as (cat, fake, virtual):
        fake.silent = {request_limits.POLICY_KEY}
        read = asyncio.Event()
        current = cat.reader.current

        async def answered() -> Any:
            snapshot = await current()
            asyncio.get_running_loop().call_soon(read.set)  # its deadline is gone
            return snapshot

        monkeypatch.setattr(cat.reader, "current", answered)
        with caplog.at_level("WARNING", logger=catalogue_module.__name__):
            running = asyncio.create_task(cat.check())
            await entered(fake)
            await asyncio.wait_for(read.wait(), WAIT)
            virtual.advance(virtual.clock.now + 30)
            await asyncio.wait_for(running, WAIT)
        assert not cat._failed
        assert ids_of(await cat.view()) == ["qwen", "apertus"]
    (late,) = [r for r in caplog.records if "deadline" in r.getMessage()]
    assert late.config_key == request_limits.POLICY_KEY


async def test_the_fresh_read_of_a_write_ends_at_the_deadline_as_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N1: a PUT never waits on a silent store, or behind a check, past the deadline."""
    with rig(monkeypatch) as (cat, fake, virtual):
        await cat.check()
        fake.silent = {catalogue_module.BUCKET_KEY}
        behind = asyncio.create_task(cat.check())  # holds the reader's lock
        await entered(fake)
        armed = len(virtual.armed)
        asked = asyncio.create_task(cat.stored(seeded=True))
        await asyncio.sleep(0)
        assert [s for _, s, _ in virtual.armed[armed:]] == [30]
        virtual.advance(virtual.clock.now + 30)
        state = await asyncio.wait_for(asked, WAIT)
        await asyncio.wait_for(behind, WAIT)
    assert (state.source, state.outcome, state.sha256) == ("none", "unreadable", None)


# ──────────────────────────── the loop, at three times ───────────────────


class Loop:
    """The REAL refresh loop: its sleep ends when the test says so."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asleep = asyncio.Event()
        self.wake = asyncio.Event()
        self.slept: list[float] = []
        monkeypatch.setattr(catalogue_module, "sleep", self.sleep)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.asleep.set()
        await self.wake.wait()
        self.wake.clear()

    async def checked(self) -> None:
        await asyncio.wait_for(self.asleep.wait(), WAIT)
        self.asleep.clear()


async def test_at_three_times_one_silent_check_never_stops_chat_and_two_do_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refresh, stale = 100, 300
    loop = Loop(monkeypatch)
    with rig(monkeypatch, **{REFRESH: refresh, STALE: stale}) as (cat, fake, virtual):

        async def offered() -> bool:
            return (await cat.offer("qwen")).model == "qwen"

        async def check_at(now: float) -> None:
            virtual.advance(now)
            loop.wake.set()

        async def silent_check(start: float) -> None:
            fake.silent = {catalogue_module.BUCKET_KEY}
            await check_at(start)
            await entered(fake)
            virtual.advance(start + refresh / 2)
            await loop.checked()

        async with cat.running():
            await loop.checked()
            ok = virtual.clock.now  # the last good check ended here
            await silent_check(ok + 100)  # ends at ok + 150
            for later in (150, 200, 249.999):
                virtual.advance(ok + later)
                assert await offered(), later
            fake.silent = set()  # the next check is good: it starts at ok + 250
            await check_at(ok + 250)
            await loop.checked()
            assert await offered() and not cat._failed

            ok = virtual.clock.now
            await silent_check(ok + 100)
            await silent_check(ok + 250)  # ends at ok + 300, the limit itself
            assert await offered()
            virtual.advance(ok + 300.001)
            assert not await offered()
            fake.silent = set()
            await check_at(ok + 400)
            await loop.checked()
            assert await offered()


# ──────────────────────────── the policy rule ────────────────────────────


@pytest.mark.parametrize(("refresh", "stale"), [(100, 200), (100, 299), (60, 179)])
def test_less_than_three_intervals_is_refused(refresh: int, stale: int) -> None:
    body = json.loads(limits_document(**{REFRESH: refresh, STALE: stale}))
    with pytest.raises(SchemaError):
        RequestLimitsSchema().parse(body)


# ──────────────────────────── the abandoned read ends ────────────────────


class SilentServer:
    """Accepts connections and never answers; counts them (a retry is one more)."""

    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.accepted: list[socket.socket] = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                self.accepted.append(self.listener.accept()[0])

    @property
    def endpoint(self) -> str:
        return f"127.0.0.1:{self.listener.getsockname()[1]}"

    def close(self) -> None:
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        self.thread.join(WAIT)
        for connection in self.accepted:
            connection.close()


BACKENDS = {
    "minio": (
        {
            "AUDITTRACE_OBJECT_STORAGE_BACKEND": "minio",
            "AUDITTRACE_MINIO_SECRET_KEY": "k",
        },
        "AUDITTRACE_MINIO_URL",
        urllib3.exceptions.ReadTimeoutError,
    ),
    "aws": (
        {
            "AUDITTRACE_OBJECT_STORAGE_BACKEND": "aws",
            "AUDITTRACE_AWS_REGION": "eu-central-1",
            "AUDITTRACE_AWS_BUCKET": "shared",
            "AUDITTRACE_AWS_PRIVATE_BUCKET": "private",
            "AUDITTRACE_AWS_USE_IRSA": "false",
            "AUDITTRACE_AWS_ACCESS_KEY_ID": "a",
            "AUDITTRACE_AWS_SECRET_ACCESS_KEY": "s",
        },
        "AUDITTRACE_AWS_ENDPOINT_URL",
        BotoReadTimeoutError,
    ),
}


@pytest.mark.parametrize("backend", list(BACKENDS))
def test_a_bounded_read_of_a_silent_server_ends_with_no_retry(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, url_name, error = BACKENDS[backend]
    with contextlib.ExitStack() as stack:
        server = SilentServer()
        stack.callback(server.close)
        stack.enter_context(
            settings_env(monkeypatch, **env, **{url_name: f"http://{server.endpoint}"})
        )
        with store.bounded(0.2), pytest.raises(error):
            store.stat_object("policy/models/catalogue.json")
        assert len(server.accepted) == 1


async def test_each_store_operation_of_a_check_gets_half_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []

    class Absent:
        def stat_object(self, bucket: str, key: str) -> Any:
            raise store.ObjectNotFoundError(key)

    def provider(timeout_s: float) -> Absent:
        seen.append(timeout_s)
        return Absent()

    monkeypatch.setattr(store, "_bounded_provider", provider)
    built = catalogue_module.new_catalogue(lambda: None)
    forget_limits()
    with contextlib.ExitStack() as stack:
        stack.callback(forget_limits)
        await built.check()
        await built.stored(seeded=True)
    assert seen == [15, 15, 15]  # policy and catalogue of the check, then the write


def test_outside_a_bounded_read_the_shared_provider_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audittrace.dependencies import container

    shared = object()
    monkeypatch.setitem(container._instances, "object_storage", shared)
    env, url_name, _ = BACKENDS["minio"]
    with settings_env(monkeypatch, **env, **{url_name: "http://127.0.0.1:1"}):
        with store.bounded(1):
            assert store._provider() is not shared
        assert store._provider() is shared


def test_the_bounded_client_is_built_once_per_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, url_name, _ = BACKENDS["minio"]
    with settings_env(monkeypatch, **env, **{url_name: "http://127.0.0.1:1"}):
        with store.bounded(3):
            one, again = store._provider(), store._provider()
        with store.bounded(4):
            other = store._provider()
    assert one is again
    assert other is not one


@pytest.mark.parametrize("backend", list(BACKENDS))
def test_the_bounded_client_has_the_timeout_on_connect_and_read(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, url_name, _ = BACKENDS[backend]
    with settings_env(monkeypatch, **env, **{url_name: "http://127.0.0.1:1"}):
        with store.bounded(7):
            client = store._provider()._client
    if backend == "minio":
        pool = client._http.connection_pool_kw
        got = (pool["timeout"].connect_timeout, pool["timeout"].read_timeout)
        attempts = 1 if pool["retries"].total is False else 2
    else:
        config = client.meta.config
        got = (config.connect_timeout, config.read_timeout)
        attempts = config.retries["total_max_attempts"]
    assert (got, attempts) == ((7, 7), 1)


def test_no_bound_is_left_behind_after_an_error() -> None:
    with contextlib.suppress(RuntimeError), store.bounded(1):
        raise RuntimeError("x")
    assert store._TIMEOUT_S.get() is None
