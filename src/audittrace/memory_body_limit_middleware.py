"""Refuse an oversized memory write request before its body is spooled or parsed.

FastAPI reads the whole body (multipart parts are spooled to disk without a
limit, JSON is parsed in memory) before a route handler runs, so a handler's own
size check comes too late to bound what the server RECEIVES. This pure ASGI
middleware bounds it: by ``Content-Length`` when the client declares one, and
by counting the stream when it does not.

On the image route a declared oversize still reaches the application, with a
``receive`` that raises at once: the token is checked and no byte is read.
"""

from __future__ import annotations

import json
from typing import Any

from audittrace.image_request_gate import IMAGE_PATH, ImageRequestGate
from audittrace.memory_request_too_large_error import MemoryRequestTooLargeError
from audittrace.services.memory_write_limit import request_body_ceiling
from audittrace.services.request_limits import policy as request_limits

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})
_PREFIXES = ("/memory/", "/mcp")


class MemoryBodyLimitMiddleware:
    """413 for a memory write request whose body is over its path's ceiling."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._images = ImageRequestGate()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if (
            scope["type"] != "http"
            or scope.get("method") not in _WRITE_METHODS
            or not path.startswith(_PREFIXES)
        ):
            await self.app(scope, receive, send)
            return
        if path.rstrip("/") == IMAGE_PATH:
            await (
                request_limits.current()
            )  # one refresh per image request, before any bound is read
            await self._images.serve(self._limit, scope, receive, send)
            return
        await self._limit(scope, receive, send)

    async def _limit(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        ceiling = request_body_ceiling(path)
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        declared_over = (
            declared is not None and declared.isdigit() and int(declared) > ceiling
        )
        if declared_over and path.rstrip("/") != IMAGE_PATH:
            await self._refuse(send, ceiling, path)
            return

        received = 0
        overflowed = declared_over
        answered = False
        unauthenticated = False

        async def counted_receive() -> dict[str, Any]:
            nonlocal received, overflowed
            if declared_over:
                raise MemoryRequestTooLargeError
            message: dict[str, Any] = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > ceiling:
                    overflowed = True
                    raise MemoryRequestTooLargeError
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            # The framework turns an error raised while it reads the body into
            # its own 400. Once the ceiling is passed, the only answer is 413,
            # except the 401 of a caller with no valid token.
            nonlocal answered, unauthenticated
            if message["type"] == "http.response.start" and message["status"] == 401:
                unauthenticated = declared_over and not answered
            if overflowed and not unauthenticated:
                if not answered:
                    answered = True
                    await self._refuse(send, ceiling, path)
                return
            answered = answered or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except MemoryRequestTooLargeError:
            if answered:
                raise
            await self._refuse(send, ceiling, path)

    @staticmethod
    async def _refuse(send: Any, ceiling: int, path: str) -> None:
        content = {
            "detail": f"memory request body exceeds the limit of {ceiling} bytes"
        }
        if path.rstrip("/") == IMAGE_PATH:
            content = {
                "code": "image_request_too_large",
                "message": (
                    f"a POST {IMAGE_PATH} request body exceeds the limit of "
                    f"{ceiling} bytes"
                ),
            }
        body = json.dumps(content).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
