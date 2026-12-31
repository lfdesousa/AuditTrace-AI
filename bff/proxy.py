"""The transparent, byte-identical proxy to ``/v1/chat/completions``.

The OpenAI schema on ``/v1`` is byte-inviolate
(``feedback_openai_schema_inviolate``). This module never parses,
re-serializes, or otherwise touches the request or response BODY — it
forwards the exact bytes LibreChat sent and streams back the exact bytes
the orchestrator returns, so a JSON key-order change, a whitespace
difference, or an SSE-framing change on either side can never be
introduced here even by accident. The only things this module adds are
transport-level: the minted ``Authorization`` header (replacing whatever
LibreChat sent) and an ``X-Source`` attribution header.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import httpx
from starlette.responses import StreamingResponse

from bff.config import Settings
from bff.forwarded_body import length_header

logger = logging.getLogger(__name__)

# Hop-by-hop / transport headers that must never be forwarded verbatim
# from the upstream response — Starlette's own ASGI server manages
# framing (Content-Length/Transfer-Encoding) and connection lifecycle.
_STRIPPED_RESPONSE_HEADERS = frozenset(
    {"content-length", "transfer-encoding", "connection", "keep-alive"}
)


class ProxyError(Exception):
    """Raised when the orchestrator cannot be reached at all (transport
    failure before any response was received). Callers MUST map this to
    HTTP 502 — the caller's own request was fine; the BFF's downstream
    dependency is not answering."""


async def proxy_chat_completions(
    raw_body: bytes | AsyncIterator[bytes] | None,
    content_type: str,
    minted_token: str,
    settings: Settings,
    http_client: httpx.AsyncClient,
    session_id: str | None = None,
    message_id: str | None = None,
    *,
    content_length: str | None = None,
) -> StreamingResponse:
    """Forward ``raw_body`` unchanged to the orchestrator's
    ``/v1/chat/completions`` and stream the response back byte-identical."""
    return await _proxy_post(
        settings.orchestrator_chat_path,
        raw_body,
        content_type,
        minted_token,
        settings,
        http_client,
        session_id,
        message_id,
        content_length,
    )


async def proxy_images_generations(
    raw_body: bytes | AsyncIterator[bytes] | None,
    content_type: str,
    minted_token: str,
    settings: Settings,
    http_client: httpx.AsyncClient,
    session_id: str | None = None,
    message_id: str | None = None,
    *,
    content_length: str | None = None,
) -> StreamingResponse:
    """Forward ``raw_body`` unchanged to the orchestrator's audited
    ``/v1/images/generations`` (IMAGES-AUDITED); same rules as the chat proxy."""
    return await _proxy_post(
        settings.orchestrator_images_path,
        raw_body,
        content_type,
        minted_token,
        settings,
        http_client,
        session_id,
        message_id,
        content_length,
    )


async def proxy_web_search(
    raw_body: bytes | AsyncIterator[bytes] | None,
    content_type: str,
    minted_token: str,
    settings: Settings,
    http_client: httpx.AsyncClient,
    session_id: str | None = None,
    message_id: str | None = None,
    *,
    content_length: str | None = None,
) -> StreamingResponse:
    """Forward ``raw_body`` unchanged to the orchestrator's audited ``/v1/web/search``
    (B6 WEB-SEARCH-AUDITED); same rules as the chat proxy."""
    return await _proxy_post(
        settings.orchestrator_web_search_path,
        raw_body,
        content_type,
        minted_token,
        settings,
        http_client,
        session_id,
        message_id,
        content_length,
    )


async def _proxy_post(
    path: str,
    raw_body: bytes | AsyncIterator[bytes] | None,
    content_type: str,
    minted_token: str,
    settings: Settings,
    http_client: httpx.AsyncClient,
    session_id: str | None,
    message_id: str | None,
    content_length: str | None = None,
) -> StreamingResponse:
    """The one transparent POST proxy behind both routes.

    Uses ``httpx``'s explicit build-request/send(stream=True) pair (not
    ``client.stream(...)`` as an ``async with``) so the upstream response
    object survives past this function's return — Starlette iterates a
    ``StreamingResponse``'s body AFTER the route handler returns, so a
    context manager closed here would truncate every SSE stream mid-frame.
    The upstream response is explicitly closed once the body iterator is
    exhausted (or the client disconnects), via the ``finally`` in
    :func:`_relay_body`.
    """
    url = settings.orchestrator_base_url.rstrip("/") + path
    headers = {
        "Authorization": f"Bearer {minted_token}",
        "Content-Type": content_type or "application/json",
        "X-Source": settings.proxy_source_label,
    }
    # LANGFUSE-WU-3 / SESSION-ID-BIND: the caller's own session grouping rides
    # to the orchestrator (``chat._resolve_session_id`` precedence 1). Absent or
    # blank -> no header, byte-for-byte the previous request.
    if session_id is not None and session_id.strip():
        headers["X-Session-Id"] = session_id.strip()
    # CONSOLE-AUDIT-EVIDENCE (G12''): the console message's own id, same rule.
    if message_id is not None and message_id.strip():
        headers["X-AuditTrace-Message-Id"] = message_id.strip()
    headers.update(length_header(content_length))
    request = http_client.build_request(
        "POST",
        url,
        content=raw_body or None,
        headers=headers,
        timeout=settings.orchestrator_timeout_seconds,
    )
    return await _relay_response(request, http_client)


async def proxy_models(
    minted_token: str, settings: Settings, http_client: httpx.AsyncClient
) -> StreamingResponse:
    """``GET`` the orchestrator's ``/v1/models`` with the minted token and relay the answer
    byte for byte. The caller's query string is not forwarded."""
    url = settings.orchestrator_base_url.rstrip("/") + settings.orchestrator_models_path
    request = http_client.build_request(
        "GET",
        url,
        headers={
            "Authorization": f"Bearer {minted_token}",
            "X-Source": settings.proxy_source_label,
        },
        timeout=settings.orchestrator_timeout_seconds,
    )
    return await _relay_response(request, http_client)


async def _relay_response(
    request: httpx.Request, http_client: httpx.AsyncClient
) -> StreamingResponse:
    """Send ``request`` and relay the upstream's status, headers and bytes."""
    try:
        upstream = await http_client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise ProxyError(f"orchestrator unreachable: {exc}") from exc

    response_headers = {
        k: v
        for k, v in upstream.headers.items()
        if k.lower() not in _STRIPPED_RESPONSE_HEADERS
    }
    return StreamingResponse(
        _relay_body(upstream),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
        headers=response_headers,
    )


async def _relay_body(upstream: httpx.Response) -> AsyncIterator[bytes]:
    """Yield the upstream response bytes unchanged, closing it on exit."""
    try:
        async for chunk in upstream.aiter_bytes():
            yield chunk
    finally:
        await upstream.aclose()
