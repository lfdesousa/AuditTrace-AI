"""How many files of the intake are held in memory at once."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator


class IntakeGate:
    """``limit`` places; the next caller waits."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._places = asyncio.Semaphore(limit)
        self.in_use = 0
        self.waiting = 0

    @contextlib.asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        self.waiting += 1
        try:
            await self._places.acquire()
        finally:
            self.waiting -= 1
        self.in_use += 1
        try:
            yield
        finally:
            self.in_use -= 1
            self._places.release()
