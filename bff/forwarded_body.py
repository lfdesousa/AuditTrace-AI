"""The request body as the BFF forwards it: streamed, never held whole.

IR-1 ADDENDUM-4. No route reads a body whole (``await request.body()``): the
BFF's memory must not depend on the size or the number of the bodies in flight.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from starlette.requests import Request

#: Where the body-limit middleware leaves the per-user claim of this request.
BODY_CLAIM = "bff.body_claim"


def forwarded_body(
    request: Request, sub: str
) -> tuple[AsyncIterator[bytes] | None, str | None]:
    """``(body, declared_length)`` for the upstream request.

    A request that declares no body (no ``Transfer-Encoding``, and no
    ``Content-Length`` or a zero one) forwards none, exactly as an empty body
    did when it was read whole. Otherwise the pieces are forwarded as they
    arrive, with the length the caller declared, if any.
    """
    declared = request.headers.get("content-length")
    if "transfer-encoding" not in request.headers and (
        declared is None or declared.strip() in {"", "0"}
    ):
        return None, None
    claim_body_place(request, sub)
    return request.stream(), declared


def claim_body_place(request: Request, sub: str) -> None:
    """Count this body against ``sub``. Raises the 429 of the body-limit middleware
    when ``sub`` already has its number of bodies in flight (IR-1 ADDENDUM-5, gate S1)."""
    claim = request.scope.get(BODY_CLAIM)
    if claim is not None:
        claim(sub)


def length_header(content_length: str | None) -> dict[str, str]:
    """``Content-Length`` for a streamed body, only when it is ASCII digits."""
    if (
        content_length is not None
        and content_length.isascii()
        and content_length.isdigit()
    ):
        return {"Content-Length": content_length}
    return {}
