"""The transparent, byte-faithful proxy to ``/memory/*`` (M3-WU-D2-1).

Mirrors ``bff/proxy.py``'s shape and discipline (see that module's
docstring for the byte-fidelity rationale) but is generic across HTTP
method and path suffix, since the Souvenirs panel needs the full
per-layer CRUD surface (``GET/POST/PUT/DELETE /memory/{episodic,
procedural,semantic,conversational}/...`` — see
``src/audittrace/routes/memory.py``), not one fixed endpoint.

**Fail-closed on status code, always.** A 401/403/404 the orchestrator's
``/memory`` API returns for the exchanged token is relayed byte-for-byte
— never translated, retried with a different credential, or swallowed.
There is no code path in this module that can manufacture access the
exchanged token doesn't already carry: no shared key, no cross-user
query, no ``$or`` / global escape added at this layer. Isolation (RLS,
per-user manifest scoping, ADR-062) is entirely the memory API's job;
this module only forwards bytes with a different bearer token.

**Query-string transparency + WU-1 (2026-09-17, D15).** Because this proxy
forwards ``query_string`` byte-for-byte, a caller that omits
``granularity`` on ``GET /memory/semantic`` inherits WHATEVER the
orchestrator's own default is — this module has no opinion and needs no
change when that default moves (it moved to ``document`` under WU-1). Two
real consumers ride this path with no explicit ``granularity``: the
LibreChat fork's ``AuditTraceMemory`` service (``getAllUserMemories`` /
``api/server/services/AuditTraceMemory/index.js``) and any other client of
this proxy that doesn't set the param — both are DELIBERATELY out of this
module's scope (see the WU-1/D15 fix-round-3 follow-up in the private
backlog for the fork-side consequence, a non-security display-field
inconsistency).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import httpx
from starlette.responses import StreamingResponse

from bff.config import Settings
from bff.forwarded_body import length_header

logger = logging.getLogger(__name__)

# Same hop-by-hop header set bff/proxy.py strips — Starlette's own ASGI
# server manages framing and connection lifecycle for the response it
# builds around our streamed body.
_STRIPPED_RESPONSE_HEADERS = frozenset(
    {"content-length", "transfer-encoding", "connection", "keep-alive"}
)


class MemoryProxyError(Exception):
    """Raised when the orchestrator's ``/memory`` API cannot be reached at
    all (transport failure before any response was received). Callers
    MUST map this to HTTP 502 — same discipline as ``bff.proxy.ProxyError``."""


def upstream_url(path_suffix: str, settings: Settings) -> str:
    """The memory-server URL of ``/memory/<path_suffix>``, without the query."""
    return (
        settings.orchestrator_base_url.rstrip("/")
        + settings.orchestrator_memory_path_prefix
        + "/"
        + path_suffix.lstrip("/")
    )


def is_image_upload(method: str, path_suffix: str, settings: Settings) -> bool:
    """Whether this request is ``POST /memory/images`` as the memory server will see it.

    Read from the URL the request is sent to, not from the text the caller sent: a
    ``?``, a ``#``, a repeated or trailing slash or a second percent-encoding must not
    take an upload past the per-user image number."""
    return (
        method == "POST"
        and httpx.URL(upstream_url(path_suffix, settings)).path.rstrip("/")
        == httpx.URL(upstream_url("images", settings)).path
    )


async def proxy_memory_request(
    method: str,
    path_suffix: str,
    query_string: str,
    raw_body: bytes | AsyncIterator[bytes] | None,
    content_type: str | None,
    minted_token: str,
    settings: Settings,
    http_client: httpx.AsyncClient,
    *,
    session_id: str | None = None,
    content_length: str | None = None,
) -> StreamingResponse:
    """Forward a ``/memory/<path_suffix>`` request to the orchestrator,
    byte-identical, and stream the response back byte-identical
    (including its status code — a 401/403/404 is relayed as-is, never
    reinterpreted).

    ``path_suffix`` and ``query_string`` are forwarded verbatim (no
    parsing, no re-encoding, no added filter) — the caller (``bff/app.py``)
    passes exactly what LibreChat sent after ``/memory/``. This module
    adds only the minted ``Authorization`` header and the ``X-Source``
    attribution header, same as ``bff/proxy.py``.

    ``session_id`` (LC-10a, keyword-only) is the console chat's own id. It is
    forwarded as ``X-Session-Id`` EXACTLY as ``bff/proxy.py`` does for chat:
    stripped, and an absent / ``None`` / blank value sends no header at all.
    The BFF applies no shape regex; the server's ``header_session_id`` owns
    the accepted shape. Only ``console_files`` passes it, so every other
    ``/memory/*`` proxy stays byte-identical.

    ``raw_body`` is the whole body, or an async iterator of its pieces, which
    is forwarded as it arrives and never joined (``console_images``, so that the
    BFF's memory does not grow with the size of an upload).
    ``content_length`` (keyword-only) is the length the caller declared for a
    streamed body. It is sent only when it is ASCII digits; without it the body
    goes on chunked. Bytes callers do not pass it.
    """
    url = upstream_url(path_suffix, settings)
    if query_string:
        url = f"{url}?{query_string}"
    headers = {
        "Authorization": f"Bearer {minted_token}",
        "X-Source": settings.proxy_source_label,
    }
    if content_type:
        headers["Content-Type"] = content_type
    if session_id is not None and session_id.strip():
        headers["X-Session-Id"] = session_id.strip()
    headers.update(length_header(content_length))
    request = http_client.build_request(
        method,
        url,
        content=raw_body or None,
        headers=headers,
        timeout=settings.orchestrator_timeout_seconds,
    )
    try:
        upstream = await http_client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise MemoryProxyError(f"orchestrator /memory unreachable: {exc}") from exc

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
