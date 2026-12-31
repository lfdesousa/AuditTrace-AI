"""A refused image request body leaves one audit row, one count and one log line.

A refusal of the BODY is an answer whose status is in ``BODY_REFUSALS`` that leaves
before the handler has read the body to its end, for a caller whose token verified. The row is
written before the answer leaves: if it cannot be stored the answer is 503.
A refusal the handler makes itself already has its row and is left alone.
One exception: a client that disconnects before the body ended was not refused
anything, so there is no row, no count and no line.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import Request

from audittrace.identity import UserContext
from audittrace.services.image_ingest import audit_row, metric
from audittrace.services.image_ingest.intake_items import log_ids
from audittrace.services.image_ingest.metric_labels import BODY_REFUSALS

logger = logging.getLogger(__name__)

_CALLER = "image_caller"
_HANDLER_ENTERED = "image_handler_entered"
_UNAVAILABLE = {
    "code": "image_pipeline_unavailable",
    "message": "The image pipeline is not available. Try again later.",
}


def publish_caller(request: Request, user: UserContext) -> None:
    """Hand the verified caller to the recorder of this request."""
    setattr(request.state, _CALLER, user)


def mark_handler_entered(request: Request) -> None:
    """From here on a refusal is the handler's own, and it records it: the body was
    read to its end, or the handler refuses and writes its row itself."""
    setattr(request.state, _HANDLER_ENTERED, True)


class BodyRefusalRecorder:
    """Watches one image request: what it receives and what it answers."""

    def __init__(self, state: dict[str, Any], receive: Any, send: Any) -> None:
        self._state = state
        self._receive = receive
        self._send = send
        self._replaced = False
        self._body_over = False
        self._aborted = False

    async def receive(self) -> dict[str, Any]:
        message: dict[str, Any] = await self._receive()
        if not self._body_over:
            self._body_over = message["type"] != "http.request" or not message.get(
                "more_body", False
            )
            self._aborted = message["type"] == "http.disconnect"
        return message

    async def send(self, message: dict[str, Any]) -> None:
        if self._replaced:
            return
        if message["type"] == "http.response.start" and not await self._may_answer(
            message["status"]
        ):
            self._replaced = True
            await self._unavailable()
            return
        await self._send(message)

    async def _may_answer(self, status: int) -> bool:
        """False only when this is a body refusal whose row cannot be stored."""
        user = self._state.get(_CALLER)
        failure = BODY_REFUSALS.get(status)
        if (
            self._aborted
            or user is None
            or failure is None
            or self._state.get(_HANDLER_ENTERED)
        ):
            return True
        stored = await audit_row.write_row(
            user.user_id,
            question=f"image intake refused {failure}",
            failure_code=failure,
        )
        if not stored:
            logger.error(
                "image_ingest.audit_not_stored", extra=log_ids(user.user_id, None)
            )
            return False
        metric.count_body_refused(status=status, reason=failure)
        logger.warning(
            "image_ingest.request_refused",
            extra={**log_ids(user.user_id, None), "status": status, "code": failure},
        )
        return True

    async def _unavailable(self) -> None:
        body = json.dumps(_UNAVAILABLE).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        await self._send(
            {"type": "http.response.start", "status": 503, "headers": headers}
        )
        await self._send({"type": "http.response.body", "body": body})
