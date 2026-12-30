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
    return cancelled


async def in_thread[T](
    call: Callable[[], T], *, orphaned: Callable[[T], None] | None = None
) -> T:
    """Run ``call`` in a thread and return only when it has ended.

    A cancellation is raised after the call ended. ``orphaned(result)`` then drops what
    the call made and nobody will receive (an upload the caller could never abort).
    """
    task = asyncio.ensure_future(asyncio.to_thread(call))
    cancelled = await _outlast(task)
    if cancelled is None:
        return task.result()
    if task.exception() is None and orphaned is not None:
        dropping = asyncio.ensure_future(asyncio.to_thread(orphaned, task.result()))
        await _outlast(dropping)
        if dropping.exception() is not None:
            logger.error(
                "image_ingest.staged_abort_failed", exc_info=dropping.exception()
            )
    elif task.exception() is not None:
        logger.error("image_ingest.quarantine_failed", exc_info=task.exception())
    raise cancelled
