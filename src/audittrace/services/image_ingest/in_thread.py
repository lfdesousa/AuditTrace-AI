"""A blocking store call in a thread that is never left running behind."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from typing import Any, cast

logger = logging.getLogger(__name__)


class _Call[T]:
    """One call and what came of it, held HERE and never by the executor.

    A worker thread keeps its own references to the function it ran and to what that
    returned or raised until it is scheduled again, which can be after the loop has
    already resumed the waiter. The function it runs is ``run`` of this object, which
    keeps the outcome here, lets go of the call and returns ``None``; the waiter then
    takes the outcome out, so the worker is left with an empty object.
    """

    __slots__ = ("call", "error", "value")

    def __init__(self, call: Callable[[], T]) -> None:
        self.call: Callable[[], T] | None = call
        self.value: T | None = None
        self.error: BaseException | None = None

    def run(self) -> None:
        call, self.call = cast(Callable[[], T], self.call), None
        try:
            self.value = call()
        except BaseException as exc:  # noqa: BLE001 - raised again by the waiter
            self.error = exc
        # the error's traceback holds this frame: a local left here would be a cycle
        del call, self


async def _outlast(task: asyncio.Future[Any]) -> asyncio.CancelledError | None:
    """Wait for ``task`` to end, whatever cancels the waiter; answer the cancellation."""
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancelled = exc
    try:
        return cancelled
    finally:
        # the cancellation's traceback holds this frame
        del task, cancelled


async def _drop_unreceived[T](
    value: T | None,
    error: BaseException | None,
    orphaned: Callable[[T], None] | None,
) -> None:
    """For a cancelled waiter: drop what the ended call made, or log why it failed."""
    if error is not None:
        logger.error("image_ingest.quarantine_failed", exc_info=error)
    elif orphaned is not None:
        drop: _Call[None] = _Call(functools.partial(orphaned, cast(T, value)))
        dropping = asyncio.ensure_future(asyncio.to_thread(drop.run))
        await _outlast(dropping)
        failed, drop.error = dropping.exception() or drop.error, None
        if failed is not None:
            logger.error("image_ingest.staged_abort_failed", exc_info=failed)


async def in_thread[T](
    call: Callable[[], T], *, orphaned: Callable[[T], None] | None = None
) -> T:
    """Run ``call`` in a thread and return only when it has ended.

    A cancellation is raised after the call ended. ``orphaned(result)`` then drops what
    the call made and nobody will receive (an upload the caller could never abort).

    Nothing handled here stays in memory after its last user, and the worker thread
    holds none of it once the waiter resumes (see ``_Call``). An error's traceback
    holds this frame, so the frame lets go of the outcome, the error and the
    cancellation before it is left. A reference cycle would keep the failed call's
    frames, and the part in them, until the cyclic collector runs.
    """
    made = _Call(call)
    task = asyncio.ensure_future(asyncio.to_thread(made.run))
    cancelled = await _outlast(task)
    error = value = None
    try:
        # the task itself fails only when the call never ran
        error, made.error = task.exception() or made.error, None
        value, made.value = made.value, None
        if cancelled is None:
            if error is not None:
                raise error
            return cast(T, value)
        await _drop_unreceived(value, error, orphaned)
        raise cancelled
    finally:
        del made, task, cancelled, error, value
