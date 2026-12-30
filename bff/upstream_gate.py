"""At most ``upstream_max_connections`` upstream requests at once (IR-1 ADDENDUM-5, gate S2).

The number is read from the request limits at every entry, so a policy change applies
to the next request with no new client. A caller that finds no place waits at most
``upstream_acquire_timeout_seconds`` and is then refused (``UpstreamBusyError``: the
503 ``bff_busy``), instead of waiting for as long as the upstream timeout.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib

import httpx

from bff import request_limits
from bff.upstream_busy_error import UpstreamBusyError


class UpstreamGate:
    """Places for upstream requests; the first waiter gets the first free place."""

    def __init__(self) -> None:
        self.in_use = 0
        self._waiters: collections.deque[asyncio.Future[None]] = collections.deque()

    async def enter(self) -> None:
        limits = request_limits.current()
        if self.in_use < limits.upstream_max_connections and not self._waiters:
            self.in_use += 1
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            async with asyncio.timeout(limits.upstream_acquire_timeout_seconds):
                await waiter
        except BaseException as exc:
            if waiter.done() and not waiter.cancelled():
                self.leave()  # the place arrived together with the timeout: give it back
            else:
                waiter.cancel()
                with contextlib.suppress(ValueError):
                    self._waiters.remove(waiter)
            if isinstance(exc, TimeoutError):
                raise UpstreamBusyError from None
            raise

    def leave(self) -> None:
        self.in_use -= 1
        limit = request_limits.current().upstream_max_connections
        while self._waiters and self.in_use < limit:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self.in_use += 1
                waiter.set_result(None)


class _HeldStream(httpx.AsyncByteStream):
    """The upstream answer; its place is given back when the answer is closed."""

    def __init__(self, inner: httpx.AsyncByteStream, held: contextlib.AsyncExitStack):
        self._inner = inner
        self._held = held

    def __aiter__(self):  # type: ignore[no-untyped-def]
        return self._inner.__aiter__()

    async def aclose(self) -> None:
        await self._held.aclose()


class GatedTransport(httpx.AsyncBaseTransport):
    """Every request of the one client takes a place for as long as its answer is open."""

    def __init__(self, inner: httpx.AsyncBaseTransport, gate: UpstreamGate) -> None:
        self._inner = inner
        self.gate = gate

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await self.gate.enter()
        async with contextlib.AsyncExitStack() as stack:
            stack.callback(self.gate.leave)
            response = await self._inner.handle_async_request(request)
            assert isinstance(response.stream, httpx.AsyncByteStream)
            stack.push_async_callback(response.stream.aclose)
            held = stack.pop_all()
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=_HeldStream(response.stream, held),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()
