"""The bounded call to an image upstream (IMAGES-AUDITED sections 4.2, 5, 7).

* The outbound headers are built from nothing: ``Content-Type`` and, when the route has a
  key, ``Authorization: Bearer <provider key>``. Nothing is copied from the inbound
  request (no JWT, cookie, session or message id, no forwarded-for).
* The call runs inside ``suppress_http_instrumentation()``: the httpx instrumentor would
  otherwise inject ``traceparent`` / ``baggage`` into a third party's request (operator
  decision 2026-12-01; a request hook or a transport subclass does NOT stop it, measured).
* The body is read while streaming and the read stops at ``images_max_response_bytes``.
* Every outcome is classified into the closed failure set; upstream text only reaches the
  audit row's ``error_detail`` (never the caller).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from opentelemetry.instrumentation.utils import suppress_http_instrumentation

from audittrace.routes._upstream_errors import error_detail_from_text
from audittrace.services.images.errors import ImagesError
from audittrace.services.images.request import has_nul
from audittrace.services.images.route import ResolvedRoute

#: How much of a non-2xx body is read (the row keeps a shorter prefix still).
_ERROR_BODY_READ = 65_536
_PATH = "/images/generations"


def _headers(route: ResolvedRoute) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if route.api_key:
        headers["Authorization"] = f"Bearer {route.api_key}"
    return headers


def _too_large(limit: int) -> ImagesError:
    return ImagesError(
        "images_response_too_large",
        502,
        "The image upstream answered with more data than this deployment accepts.",
        error_detail=f"response exceeds images_max_response_bytes={limit}",
    )


async def _read(response: httpx.Response, limit: int, *, truncate: bool) -> bytes:
    """Read the body, stopping at ``limit``: a 2xx body past it is refused, a non-2xx
    body is truncated (only its prefix goes to the row)."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            if truncate:
                chunks.append(chunk[: len(chunk) - (total - limit)])
                break
            raise _too_large(limit)
        chunks.append(chunk)
    return b"".join(chunks)


def _classify(status: int, text: str) -> ImagesError:
    if has_nul(text):
        # The stored detail keeps upstream text; text Postgres cannot store is not kept.
        return ImagesError(
            "images_bad_upstream_body",
            502,
            "The image upstream answered with a body this gateway cannot use.",
            error_detail=f"status={status}: the upstream text holds a NUL character",
        )
    detail = error_detail_from_text(status, text)
    if status in (401, 403):
        return ImagesError(
            "images_upstream_auth",
            502,
            "The image upstream refused this gateway's credentials. Contact an "
            "administrator: the cause is the server configuration, not your request.",
            error_detail=detail,
        )
    if 400 <= status < 500:
        return ImagesError(
            "images_upstream_rejected",
            400,
            "The image upstream rejected this request.",
            error_detail=detail,
        )
    return ImagesError(
        "images_upstream_error",
        502,
        "The image upstream failed. Try again in a moment.",
        error_detail=detail,
    )


async def generate(
    client: httpx.AsyncClient,
    route: ResolvedRoute,
    body: dict[str, Any],
    *,
    timeout_s: float,
    max_bytes: int,
) -> bytes:
    """POST ``body`` to the route's ``/images/generations``; return the 2xx body bytes."""
    url = route.base_url.rstrip("/") + _PATH
    try:
        content = json.dumps(body, ensure_ascii=False).encode()
    except (UnicodeError, ValueError, RecursionError):
        raise ImagesError(
            "images_bad_request",
            400,
            "The request body holds text that cannot be encoded as UTF-8.",
            error_detail="the upstream body cannot be encoded as UTF-8",
            param="body",
        ) from None
    try:
        async with asyncio.timeout(timeout_s):
            with suppress_http_instrumentation():
                async with client.stream(
                    "POST",
                    url,
                    content=content,
                    headers=_headers(route),
                    timeout=timeout_s,
                ) as response:
                    if 200 <= response.status_code < 300:
                        return await _read(response, max_bytes, truncate=False)
                    raw = await _read(
                        response, min(max_bytes, _ERROR_BODY_READ), truncate=True
                    )
                    status = response.status_code
    except (TimeoutError, httpx.TimeoutException):
        raise ImagesError(
            "images_upstream_timeout",
            504,
            "The image upstream did not answer in time.",
            error_detail=f"no answer within images_upstream_timeout_s={timeout_s:g}",
        ) from None
    except httpx.HTTPError as exc:
        raise ImagesError(
            "images_upstream_error",
            502,
            "The image upstream cannot be reached.",
            error_detail=f"upstream request failed: {type(exc).__name__}",
        ) from None
    raise _classify(status, raw.decode("utf-8", errors="replace"))
