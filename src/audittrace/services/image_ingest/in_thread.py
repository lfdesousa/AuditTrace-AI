"""A blocking store call in a thread that is never left running behind."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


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
    task: asyncio.Future[T], orphaned: Callable[[T], None] | None
) -> None:
    """For a cancelled waiter: drop what the ended call made, or log why it failed."""
    if task.exception() is not None:
        logger.error("image_ingest.quarantine_failed", exc_info=task.exception())
    elif orphaned is not None:
        dropping = asyncio.ensure_future(asyncio.to_thread(orphaned, task.result()))
        await _outlast(dropping)
        if dropping.exception() is not None:
            logger.error(
                "image_ingest.staged_abort_failed", exc_info=dropping.exception()
            )


async def in_thread[T](
    call: Callable[[], T], *, orphaned: Callable[[T], None] | None = None
) -> T:
    """Run ``call`` in a thread and return only when it has ended.

    A cancellation is raised after the call ended. ``orphaned(result)`` then drops what
    the call made and nobody will receive (an upload the caller could never abort).

    Nothing raised here stays in memory after its last user: an error's traceback holds
    this frame, so the frame lets go of the task (which holds the error) and of the
    cancellation before it is left. A reference cycle would keep the failed call's
    frames, and the part in them, until the cyclic collector runs.
    """
    task = asyncio.ensure_future(asyncio.to_thread(call))
    cancelled = await _outlast(task)
    try:
        if cancelled is None:
            return task.result()
        await _drop_unreceived(task, orphaned)
        raise cancelled
    finally:
        del task, cancelled
