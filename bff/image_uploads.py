"""How many image uploads each user has in flight, until the answer ends (IR-1 ADDENDUM-5).

The memory server admits a few image requests at a time and an upload holds its place
there until it is answered, so one user may hold only
``image_uploads_in_flight_per_user`` of them. Over that number the upload is refused
429 before its body is read, and the refusal leaves a log line.
"""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from collections.abc import Iterator

from starlette.requests import Request

from bff import request_limits
from bff.body_limit_middleware import refuse_in_flight

logger = logging.getLogger(__name__)

_in_flight: Counter[str] = Counter()


def reset_for_tests() -> None:
    _in_flight.clear()


@contextlib.contextmanager
def place(request: Request, sub: str) -> Iterator[None]:
    """Hold one of ``sub``'s image places for the block; raise the 429 when none is left."""
    limit = request_limits.current().image_uploads_in_flight_per_user
    if _in_flight[sub] >= limit:
        refuse_in_flight(
            request.scope,
            "upload_in_flight_limit",
            f"at most {limit} image uploads at a time; wait for one to finish",
            sub,
        )
    _in_flight[sub] += 1
    try:
        yield
    finally:
        _in_flight[sub] -= 1
        if not _in_flight[sub]:
            del _in_flight[sub]
