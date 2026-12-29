"""The image route's two request bounds: places at the door and a body deadline.

At most ``image_ingest_request_concurrency`` image requests are inside the
application at once (the next one waits, its body unread). All ``receive()`` calls
of one request share one deadline for the BODY; on expiry the request is answered
408 and its place is freed. Handler work is never timed. A body refused before the
handler runs is recorded on its way out (``image_body_refusal``).
"""

from __future__ import annotations

import asyncio
import json
import weakref
from typing import Any

from audittrace.config import get_settings
from audittrace.image_body_refusal import BodyRefusalRecorder

IMAGE_PATH = "/memory/images"


class ImageRequestGate:
    """Places per running loop, and the deadline-bound ``receive``."""

    def __init__(self) -> None:
        self._places: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakKeyDictionary()

    def places(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if loop not in self._places:
            limit = get_settings().image_ingest_request_concurrency
            self._places[loop] = asyncio.Semaphore(limit)
        return self._places[loop]

    async def serve(self, app: Any, scope: Any, receive: Any, send: Any) -> None:
        """Run ``app`` for one image request inside a place and a body deadline."""
        async with self.places():
            state = scope.setdefault("state", {})
            recorder = BodyRefusalRecorder(state, receive, send)
            await self._timed(app, scope, recorder.receive, recorder.send)

    async def _timed(self, app: Any, scope: Any, receive: Any, send: Any) -> None:
        seconds = get_settings().image_ingest_body_timeout_seconds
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
