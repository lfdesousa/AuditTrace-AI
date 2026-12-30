"""The image route's two request bounds: places at the door and a body deadline.

At most ``image_ingest_request_concurrency`` image requests are inside the
application at once (the next one waits, its body unread). All ``receive()`` calls
of one request share one deadline for the BODY; on expiry the request is answered
408 and its place is freed. Handler work is never timed. A body refused before the
handler runs is recorded on its way out (``image_body_refusal``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import weakref
from collections.abc import AsyncIterator
from typing import Any

from audittrace.image_body_refusal import BodyRefusalRecorder
from audittrace.services.request_limits import policy as request_limits

IMAGE_PATH = "/memory/images"


class _Places:
    """Places whose number is read at every entry, so a policy change needs no restart."""

    def __init__(self) -> None:
        self.in_use = 0
        self._changed = asyncio.Condition()

    @contextlib.asynccontextmanager
    async def one(self, limit: int) -> AsyncIterator[None]:
        async with self._changed:
            await self._changed.wait_for(lambda: self.in_use < limit)
            self.in_use += 1
        try:
            yield
        finally:
            self.in_use -= 1
            async with self._changed:
                self._changed.notify_all()


class ImageRequestGate:
    """Places per running loop, and the deadline-bound ``receive``."""

    def __init__(self) -> None:
        self._places: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Places] = (
            weakref.WeakKeyDictionary()
        )

    def places(self) -> _Places:
        loop = asyncio.get_running_loop()
        if loop not in self._places:
            self._places[loop] = _Places()
        return self._places[loop]

    async def serve(self, app: Any, scope: Any, receive: Any, send: Any) -> None:
        """Run ``app`` for one image request inside a place and a body deadline."""
        async with self.places().one(request_limits.in_force().image_request_places):
            state = scope.setdefault("state", {})
            recorder = BodyRefusalRecorder(state, receive, send)
            await self._timed(app, scope, recorder.receive, recorder.send)

    async def _timed(self, app: Any, scope: Any, receive: Any, send: Any) -> None:
        seconds = request_limits.in_force().image_body_timeout_seconds
        deadline = asyncio.get_running_loop().time() + seconds
        body_done = False
        expired = False
        answered = False

        async def timed_receive() -> dict[str, Any]:
            nonlocal body_done, expired
            if body_done:
                message: dict[str, Any] = await receive()
                return message
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError:
                expired = True
                raise
            body_done = message["type"] != "http.request" or not message.get(
                "more_body", False
            )
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            # the framework turns a failed body read into its own 400: once the
            # deadline passed, the only answer is the 408
            nonlocal answered
            if expired:
                if not answered:
                    answered = True
                    await self._timed_out(send, seconds)
                return
            answered = answered or message["type"] == "http.response.start"
            await send(message)

        try:
            await app(scope, timed_receive, guarded_send)
        except TimeoutError:
            if not expired or answered:
                raise
            await self._timed_out(send, seconds)

    @staticmethod
    async def _timed_out(send: Any, seconds: int) -> None:
        detail = f"the request body was not received within {seconds} seconds"
        body = json.dumps({"detail": detail}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 408,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
