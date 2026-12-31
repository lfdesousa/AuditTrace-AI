"""Bound every request body: its size, the time it may take, and how many are in flight.

No route reads a body whole: each forwards the pieces as they arrive (IR-1
ADDENDUM-4). This pure ASGI middleware bounds what a caller can hold open. Every
number is read from ``bff.request_limits`` at the moment of use (ADDENDUM-5):

* size: by ``Content-Length`` when declared, and by counting the stream always;
* time: an idle deadline between two pieces and a total deadline for the body, so
  a caller that stops sending frees its upstream connection (408);
* number: at most ``max_bodies_in_flight`` bodies at once (503), and at most
  ``max_bodies_in_flight_per_user`` of them for one verified user (429), on every
  route. The user is known only once a route has verified the token, so the route
  claims the place (``bff.forwarded_body.claim_body_place``) before it reads a byte.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import MutableMapping
from typing import Any

from starlette.requests import ClientDisconnect

from bff import request_limits
from bff.body_limit_refusal import (
    REQUEST_TOO_LARGE_STATUS,
    request_too_large_response,
)
from bff.chat_refusal import ChatRefusal
from bff.chat_refusals import _inbound_trace_id
from bff.forwarded_body import BODY_CLAIM
from bff.request_body_refused_error import RequestBodyRefusedError
from bff.request_too_large_error import RequestTooLargeError
from bff.upstream_busy_error import UpstreamBusyError

logger = logging.getLogger(__name__)

Answer = tuple[int, tuple[Any, bytes]]
#: Where a route leaves the answer of a refusal it raised itself.
REFUSED = "bff.body_refused"
#: Where the verified user of the request is left, for the line of an aborted body.
SUB = "bff.body_sub"


def declares_body(headers: dict[bytes, bytes]) -> bool:
    """Whether the request announces a body (HTTP/1.1 framing headers)."""
    declared = headers.get(b"content-length")
    return b"transfer-encoding" in headers or (
        declared is not None and declared.strip() not in {b"", b"0"}
    )


def _answer(status: int, code: str, kind: str, message: str) -> Answer:
    refusal = ChatRefusal(status, code, kind, message)
    body = json.dumps({**refusal.body(), "detail": refusal.message}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    return status, (headers, body)


BUSY = _answer(
    503,
    "bff_busy",
    "server_error",
    "too many requests are in flight; try again",
)
TIMED_OUT = _answer(
    408,
    "request_body_timeout",
    "invalid_request_error",
    "the request body stopped arriving",
)


def _log_too_large(path: str) -> None:
    """The one line of a 413, declared or streamed (ADDENDUM-5 B4)."""
    logger.warning("request.refused code=request_too_large status=413 path=%s", path)


def refuse_in_flight(
    scope: MutableMapping[str, Any], code: str, message: str, sub: str
) -> None:
    """Refuse this request 429 for ``sub``: one log line, then the refusal is raised."""
    scope[REFUSED] = _answer(429, code, "rate_limit_error", message)
    logger.warning(
        "request.refused code=%s status=429 path=%s sub=%s",
        code,
        scope.get("path", ""),
        sub,
    )
    raise RequestBodyRefusedError


def ceiling_of(path: str) -> int:
    """The most bytes a request to ``path`` may carry."""
    limits = request_limits.current()
    own = {
        "/console/files": limits.console_files_max_body_bytes,
        "/console/images": limits.image_request_max_bytes,
    }
    if path.rstrip("/") in own:
        return own[path.rstrip("/")]
    if path.startswith("/memory/"):
        return limits.memory_max_body_bytes
    return limits.json_max_body_bytes


class BodyLimitMiddleware:
    """413, 408, 429 or 503 for a request the BFF will not carry."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.bodies_in_flight = 0
        self.user_bodies: Counter[str] = Counter()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        # Every method: the proxies consume the body whatever the verb, so a
        # GET or DELETE carrying a body is bounded just the same.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        ceiling = ceiling_of(path)
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > ceiling:
            _log_too_large(path)
            await self._send(
                send, (REQUEST_TOO_LARGE_STATUS, request_too_large_response(ceiling))
            )
            return
        with contextlib.ExitStack() as place:
            if declares_body(headers) and not self._enter(place, path):
                await self._send(send, BUSY)
                return
            await self._carry(scope, receive, send, ceiling, place)

    def _enter(self, place: contextlib.ExitStack, path: str) -> bool:
        """Take a body place until ``place`` closes; False when none is free."""
        if self.bodies_in_flight >= request_limits.current().max_bodies_in_flight:
            logger.warning("request.refused code=bff_busy status=503 path=%s", path)
            return False
        self.bodies_in_flight += 1
        place.callback(self._leave)
        return True

    def _leave(self) -> None:
        self.bodies_in_flight -= 1

    def _claim(
        self, scope: dict[str, Any], place: contextlib.ExitStack, sub: str
    ) -> None:
        """Count this body against its verified user, until ``place`` closes."""
        scope[SUB] = sub
        limit = request_limits.current().max_bodies_in_flight_per_user
        if self.user_bodies[sub] >= limit:
            refuse_in_flight(
                scope,
                "body_in_flight_limit",
                f"at most {limit} requests with a body at a time for one user; "
                "wait for one to finish",
                sub,
            )
        self.user_bodies[sub] += 1
        place.callback(self._release, sub)

    def _release(self, sub: str) -> None:
        self.user_bodies[sub] -= 1
        if not self.user_bodies[sub]:
            del self.user_bodies[sub]

    async def _carry(
        self,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
        ceiling: int,
        place: contextlib.ExitStack,
    ) -> None:
        limits = request_limits.current()
        loop = asyncio.get_running_loop()
        path = scope.get("path", "")
        idle = limits.body_idle_timeout_seconds
        total_deadline = loop.time() + limits.body_total_timeout_seconds
        received = 0
        answered = False
        body_done = False
        holds_place = declares_body(dict(scope.get("headers") or []))
        scope[BODY_CLAIM] = lambda sub: self._claim(scope, place, sub)

        async def bounded_receive() -> dict[str, Any]:
            nonlocal received, body_done, holds_place
            if body_done:
                # the body is in: only the disconnect is still to come, and that may
                # take as long as it likes
                message: dict[str, Any] = await receive()
                return message
            if answered:
                # the answer is on its way: no deadline (a stream waits here for the
                # disconnect), but the ceiling below still bounds what is carried
                message = await receive()
            else:
                try:
                    async with asyncio.timeout_at(
                        min(loop.time() + idle, total_deadline)
                    ):
                        message = await receive()
                except TimeoutError:
                    scope[REFUSED] = TIMED_OUT
                    logger.warning(
                        "request.refused code=request_body_timeout status=408 "
                        "path=%s received=%d",
                        path,
                        received,
                    )
                    raise RequestBodyRefusedError from None
            more = message["type"] == "http.request" and message.get("more_body", False)
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > ceiling:
                    _log_too_large(path)
                    scope[REFUSED] = (
                        REQUEST_TOO_LARGE_STATUS,
                        request_too_large_response(ceiling),
                    )
                    raise RequestTooLargeError
            if more and not holds_place:
                # a body nobody announced (no framing header) still takes a place
                if not self._enter(place, path):
                    scope[REFUSED] = BUSY
                    raise RequestBodyRefusedError
                holds_place = True
            if not more:
                body_done = True
                place.close()  # the body is in: its place is free
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal answered
            refused = scope.get(REFUSED)
            if refused is not None:
                if not answered:
                    answered = True
                    await self._send(send, refused)
                return
            answered = answered or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, bounded_receive, guarded_send)
        except ClientDisconnect:
            # The caller left with its body half sent: nobody is there to answer.
            # One line, and no exception left for the server to print as an ERROR.
            headers = {
                k.decode("latin-1"): v.decode("latin-1")
                for k, v in scope.get("headers") or []
            }
            logger.warning(
                "request.aborted code=client_disconnect path=%s sub=%s "
                "inbound_trace_id=%s received=%d",
                path,
                scope.get(SUB, "-"),
                _inbound_trace_id(headers),
                received,
            )
        except UpstreamBusyError:
            if answered:
                raise
            logger.warning("request.refused code=bff_busy status=503 path=%s", path)
            await self._send(send, BUSY)
        except (RequestTooLargeError, RequestBodyRefusedError):
            refused = scope.get(REFUSED)
            if answered or refused is None:
                raise
            await self._send(send, refused)

    @staticmethod
    async def _send(send: Any, answer: Answer) -> None:
        status, (headers, body) = answer
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": body})
