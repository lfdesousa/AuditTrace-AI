"""IR-1 ADDENDUM-6 step 4: the intake's side of one staged write (``StagedFile``).

The provider's real ``StagedObject`` life cycle is used; only the three backend steps are
in memory. No wall-clock assertion: concurrency is driven by events.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import gc
import logging
import threading
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
from audittrace_object_storage import StagedObject

from audittrace.services.image_ingest.in_thread import _Call, in_thread
from audittrace.services.image_ingest.staged_file import StagedFile
from tests.fakes.staged import MemoryStagedObject

KEY = "quarantine/u-1/i-1/original"
MARKER = b"MARKER-content-7a1c"


class Recording(MemoryStagedObject):
    """Records each backend call and its thread; ``hold`` blocks a named call."""

    def __init__(self, store: Store) -> None:
        super().__init__(
            "bucket", KEY, store.put, lambda key: store.aborted.append(key)
        )
        self.owner = store

    def _run(self, name: str) -> None:
        self.owner.calls.append(name)
        self.owner.threads.append(threading.get_ident())
        if name == self.owner.hold:
            self.owner.entered.set()
            self.owner.release.wait(30)  # bounded: a red run must end
            self.owner.calls.append(f"{name} ended")
        if self.owner.fail.get(name, 0) > 0:
            self.owner.fail[name] -= 1
            raise OSError(f"{name} refused")

    def write(self, piece: bytes) -> None:
        self._run("write")
        super().write(piece)

    def seal(self) -> None:
        self._run("seal")
        super().seal()

    def commit(self) -> None:
        self._run("commit")
        super().commit()

    def abort(self) -> None:
        self._run("abort")
        super().abort()


class Store:
    def __init__(self, hold: str = "", **fail: int) -> None:
        self.calls: list[str] = []
        self.threads: list[int] = []
        self.objects: list[bytes] = []
        self.aborted: list[str] = []
        self.removed: list[str] = []
        self.fail = fail
        self.hold = hold
        self.entered = threading.Event()
        self.release = threading.Event()
        self.opened: list[StagedObject] = []

    def put(self, data: bytes) -> None:
        self.objects.append(data)

    def open(self) -> StagedObject:
        self.calls.append("open")
        self.threads.append(threading.get_ident())
        if self.fail.get("open", 0) > 0:
            self.fail["open"] -= 1
            raise OSError("open refused")
        staged = Recording(self)
        self.opened.append(staged)
        if self.hold == "open":
            self.entered.set()
            self.release.wait(30)
        return staged

    def remove(self) -> None:
        self.calls.append("remove")
        self.threads.append(threading.get_ident())
        if self.fail.get("remove", 0) > 0:
            raise OSError("remove refused")
        self.removed.append(KEY)

    def file(self) -> StagedFile:
        return StagedFile(
            user_id="u-1",
            image_id="i-1",
            key=KEY,
            uri=f"s3://bucket/{KEY}",
            open_staged=self.open,
            remove_object=self.remove,
        )


def lines(caplog: pytest.LogCaptureFixture, message: str) -> list[Any]:
    return [r for r in caplog.records if r.getMessage() == message]


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="audittrace.services.image_ingest")


async def _entered(event: threading.Event) -> None:
    """The held call began (the bound only ends a red run; nothing is timed)."""
    assert await asyncio.to_thread(event.wait, 30), "the held call never began"


async def _use(
    store: Store, then: Callable[[StagedFile], Any] | None = None
) -> StagedFile:
    async with store.file() as staged:
        await staged.write(MARKER)
        await staged.end()
        if then is not None:
            await then(staged)
    return staged


async def test_every_store_call_leaves_the_event_loop() -> None:
    """Breaks if a blocking store call runs on the loop thread."""
    store = Store()
    await _use(store, lambda s: s.commit())
    mine = threading.get_ident()
    assert store.calls == ["open", "write", "seal", "commit"]
    assert mine not in store.threads
    store = Store()
    await _use(store)
    assert store.calls[-1] == "abort" and mine not in store.threads


async def test_a_committed_write_is_one_object_and_is_not_aborted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store()
    async with store.file() as staged:
        await staged.write(MARKER)
        await staged.end()
        assert await staged.commit() is True
        assert store.objects == [MARKER]
    assert "abort" not in store.calls and not lines(
        caplog, "image_ingest.staged_aborted"
    )


async def test_leaving_without_a_commit_aborts_once_with_one_line_and_no_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if the abort is missing, doubled, or its line lacks the key or shows bytes."""
    store = Store()
    staged = await _use(store)
    await staged.abort()
    assert (store.aborted, store.objects) == ([KEY], [])
    (line,) = lines(caplog, "image_ingest.staged_aborted")
    assert (line.levelno, line.object_key, line.image_id) == (logging.INFO, KEY, "i-1")
    assert MARKER.decode() not in str([vars(r) for r in caplog.records])


async def test_an_exception_in_the_block_aborts_the_write() -> None:
    store = Store()
    with pytest.raises(RuntimeError, match="boom"):
        async with store.file() as staged:
            await staged.write(MARKER)
            raise RuntimeError("boom")
    assert store.aborted == [KEY] and store.objects == []


@pytest.mark.parametrize("call", ["open", "write", "seal"])
async def test_a_store_failure_loses_the_file_only(
    call: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if a store failure escapes, or the parts are left behind."""
    store = Store(**{call: 1})
    async with store.file() as staged:
        await staged.write(MARKER)
        await staged.end()
        assert staged.lost and await staged.commit() is False
    assert store.objects == []
    (line,) = lines(caplog, "image_ingest.quarantine_failed")
    assert line.object_key == KEY and line.exc_info is not None
    assert (store.aborted == [KEY]) is (call != "open")
    assert store.calls.count(call) == 1, "nothing is sent after the failure"


async def test_a_failed_commit_removes_the_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The state after a failed commit is unknown: breaks if the key is left."""
    store = Store(commit=1)
    async with store.file() as staged:
        await staged.write(MARKER)
        assert await staged.commit() is False
    assert store.removed == [KEY] and staged.lost
    assert not lines(caplog, "image_ingest.commit_unknown_object_may_exist")


async def test_a_refused_removal_after_a_failed_commit_names_the_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store(commit=1, remove=1)
    async with store.file() as staged:
        assert await staged.commit() is False
    (line,) = lines(caplog, "image_ingest.commit_unknown_object_may_exist")
    assert line.object_key == KEY and line.exc_info is not None


async def test_a_refused_abort_is_logged_tried_again_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store(abort=1)
    async with store.file() as staged:
        await staged.write(MARKER)
        await staged.abort()
        assert store.aborted == []
    assert store.aborted == [KEY]
    (line,) = lines(caplog, "image_ingest.staged_abort_failed")
    assert line.object_key == KEY and line.exc_info is not None


@pytest.mark.parametrize("call", ["write", "seal", "abort"])
async def test_a_cancellation_waits_for_the_running_call_then_aborts(call: str) -> None:
    """Breaks if the block is left while a store call is still running (a part that lands
    after the abort would stay as an incomplete upload)."""
    store = Store(hold=call)

    async def body() -> None:
        async with store.file() as staged:
            await staged.write(MARKER)
            await staged.end()

    task = asyncio.ensure_future(body())
    with contextlib.ExitStack() as leaving:
        leaving.callback(store.release.set)  # a red run must not hang
        await _entered(store.entered)
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        assert not task.done(), "left before the running call ended"
        store.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert store.aborted == [KEY]
        if call != "abort":
            assert store.calls.index(f"{call} ended") < store.calls.index("abort")


async def test_a_cancellation_during_the_open_drops_the_upload_nobody_holds() -> None:
    """Breaks if the object ``staged_put`` returns after the cancel is orphaned."""
    store = Store(hold="open")

    async def body() -> None:
        async with store.file():
            raise AssertionError("never entered")

    task = asyncio.ensure_future(body())
    with contextlib.ExitStack() as leaving:
        leaving.callback(store.release.set)  # a red run must not hang
        await _entered(store.entered)
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        assert not task.done()
        store.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert store.aborted == [KEY]


@pytest.mark.parametrize("refused_removal", [False, True])
async def test_a_cancellation_during_a_failing_commit_still_cleans_up(
    refused_removal: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if the cancellation stops the removal, or no line names the key of an
    object that may exist."""
    store = Store(hold="commit", commit=1, remove=int(refused_removal))

    async def body() -> None:
        async with store.file() as staged:
            await staged.write(MARKER)
            await staged.end()
            await staged.commit()

    task = asyncio.ensure_future(body())
    with contextlib.ExitStack() as leaving:
        leaving.callback(store.release.set)  # a red run must not hang
        await _entered(store.entered)
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        assert not task.done()
        store.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "remove" in store.calls
    unknown = lines(caplog, "image_ingest.commit_unknown_object_may_exist")
    if refused_removal:
        assert [line.object_key for line in unknown] == [KEY]
    else:
        assert store.removed == [KEY] and not unknown


async def test_the_removal_after_a_failed_commit_leaves_the_event_loop() -> None:
    store = Store(commit=1)
    await _use(store, lambda s: s.commit())
    assert store.removed == [KEY] and threading.get_ident() not in store.threads


class Held:
    """Stands for the bytes of a part: it must be gone when the call's error is."""


def _refusing(refs: list[weakref.ref[Held]], gate: threading.Event) -> None:
    part = Held()
    refs.append(weakref.ref(part))
    gate.wait(30)
    raise OSError("refused")


@pytest.fixture
def no_collector() -> Iterator[None]:
    """With the cyclic collector off, only a reference count can free an object."""
    with contextlib.ExitStack() as restoring:
        restoring.callback(gc.enable)
        gc.disable()
        yield


@pytest.fixture
async def lingering_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[threading.Event]:
    """Keep every worker thread where it has just published its outcome.

    The loop can resume the waiter while the worker has not moved on yet, and until it
    does, it holds what it ran, returned and raised. Left to chance this happens a few
    times in a thousand; here it happens every time. The event is set once a worker is
    parked there (the positive control); all are let go when the test ends. An async
    fixture: it ends before the loop closes, which joins the worker threads.
    """
    parked, leave = threading.Event(), threading.Event()

    def park[**P](publish: Callable[P, None]) -> Callable[P, None]:
        def published(*args: P.args, **kwargs: P.kwargs) -> None:
            publish(*args, **kwargs)
            parked.set()
            leave.wait(30)  # bounded: a broken run must end

        return published

    with contextlib.ExitStack() as restoring:
        restoring.callback(leave.set)
        for name in ("set_result", "set_exception"):
            publish = getattr(concurrent.futures.Future, name)
            monkeypatch.setattr(concurrent.futures.Future, name, park(publish))
        yield parked


@pytest.mark.parametrize("cancel", [False, True], ids=["raises", "cancelled_too"])
async def test_a_refused_call_holds_nothing_once_its_error_is_gone(
    cancel: bool, no_collector: None, lingering_worker: threading.Event
) -> None:
    """Breaks if a reference cycle keeps the frames of the failed call (and the part)."""
    refs: list[weakref.ref[Held]] = []
    gate = threading.Event()

    async def body() -> None:
        try:
            await in_thread(lambda: _refusing(refs, gate))
        except (OSError, asyncio.CancelledError):
            pass

    logging.disable(logging.CRITICAL)  # a kept log record would hold the error
    with contextlib.ExitStack() as leaving:
        leaving.callback(logging.disable, logging.NOTSET)
        leaving.callback(gate.set)
        task = asyncio.ensure_future(body())
        for _ in range(5):
            await asyncio.sleep(0)
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
        gate.set()
        await task
        assert len(refs) == 1 and refs[0]() is None
        assert lingering_worker.wait(30), "no worker was held: nothing was forced"


def _accept(made: Held) -> None:
    """An ``orphaned`` that drops what it is given."""


def _refuse(made: Held) -> None:
    raise OSError("abort refused")  # its traceback holds ``made``


@pytest.mark.parametrize(
    "orphaned", [None, _accept, _refuse], ids=["no_owner", "orphaned", "drop_refused"]
)
async def test_a_cancelled_call_holds_no_result_once_its_error_is_gone(
    orphaned: Callable[[Held], None] | None,
    no_collector: None,
    lingering_worker: threading.Event,
) -> None:
    """The success side of the cancelled path: the result nobody receives is freed."""
    refs: list[weakref.ref[Held]] = []
    gate = threading.Event()

    def call() -> Held:
        made = Held()
        refs.append(weakref.ref(made))
        gate.wait(30)
        return made

    async def body() -> None:
        try:
            await in_thread(call, orphaned=orphaned)
        except asyncio.CancelledError:
            pass

    logging.disable(logging.CRITICAL)  # a kept log record would hold the error
    with contextlib.ExitStack() as leaving:
        leaving.callback(logging.disable, logging.NOTSET)
        leaving.callback(gate.set)
        task = asyncio.ensure_future(body())
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        gate.set()
        await task
        assert len(refs) == 1 and refs[0]() is None
        assert lingering_worker.wait(30), "no worker was held: nothing was forced"


@pytest.mark.parametrize("returned", [False, True], ids=["given", "returned"])
async def test_a_finished_call_holds_nothing_it_was_given_or_made(
    returned: bool, no_collector: None, lingering_worker: threading.Event
) -> None:
    """The success path every write takes: what was handed to the call, or made by it,
    is let go when the caller drops it, not when the worker thread next moves on."""
    part = Held()
    seen = weakref.ref(part)
    if returned:
        part = await in_thread(functools.partial(lambda held: held, part))
    else:
        await in_thread(functools.partial(isinstance, part, Held))
    del part
    assert seen() is None
    assert lingering_worker.wait(30), "no worker was held: nothing was forced"


def test_a_call_whose_outcome_nobody_takes_leaves_no_cycle(no_collector: None) -> None:
    """A waiter torn down with its loop never takes the outcome: the box, the error and
    the frames it holds must still go by reference count."""
    refs: list[weakref.ref[Held]] = []

    def refused() -> None:
        part = Held()
        refs.append(weakref.ref(part))
        raise OSError("refused")

    made = _Call(refused)
    made.run()
    assert isinstance(made.error, OSError) and refs[0]() is not None  # the control
    del made
    assert refs[0]() is None


@pytest.mark.parametrize("orphaned_fails", [False, True])
async def test_in_thread_logs_what_a_cancellation_would_hide(
    orphaned_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    entered, release = threading.Event(), threading.Event()
    dropped: list[int] = []

    def call() -> int:
        entered.set()
        release.wait(30)
        if not orphaned_fails:
            raise OSError("late failure")
        return 7

    def orphaned(value: int) -> None:
        dropped.append(value)
        raise OSError("abort refused")

    task = asyncio.ensure_future(in_thread(call, orphaned=orphaned))
    with contextlib.ExitStack() as leaving:
        leaving.callback(release.set)
        await _entered(entered)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    expected = "staged_abort_failed" if orphaned_fails else "quarantine_failed"
    assert lines(caplog, f"image_ingest.{expected}")
    assert dropped == ([7] if orphaned_fails else [])
