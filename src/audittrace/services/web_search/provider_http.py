"""The shared HTTP half of the two providers: one bounded, streamed JSON GET, and the caps of
a result (spec sections 4, 7.2; ADDENDUM-1 S1, S4)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from opentelemetry.instrumentation.utils import suppress_http_instrumentation

from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.headers import base_headers
from audittrace.services.web_search.search_result import SearchResult

#: Over this the provider body is refused (read while streaming, never after a full read).
MAX_PROVIDER_BODY_BYTES = 1_000_000
TITLE_CHARS = 200
SNIPPET_CHARS = 500
URL_CHARS = 2048


def _bad_body(detail: str) -> WebSearchError:
    return WebSearchError(
        "web_search_bad_provider_body",
        502,
        "The search provider answered something this service cannot read.",
        error_detail=detail,
    )


async def _read_capped(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > MAX_PROVIDER_BODY_BYTES:
            raise _bad_body(f"provider body over {MAX_PROVIDER_BODY_BYTES} bytes")
    return bytes(body)


async def _get(
    client: httpx.AsyncClient,
    url: str,
    params: dict[str, str],
    headers: dict[str, str],
    timeout_s: float,
) -> bytes:
    async with asyncio.timeout(timeout_s):
        with suppress_http_instrumentation():
            async with client.stream(
                "GET", url, params=params, headers=headers, timeout=timeout_s
            ) as response:
                if response.status_code in (401, 403):
                    raise WebSearchError(
                        "web_search_provider_auth",
                        502,
                        "The search provider refused this service's credentials.",
                        error_detail=f"provider status {response.status_code}",
                    )
                if not 200 <= response.status_code < 300:
                    raise WebSearchError(
                        "web_search_provider_error",
                        502,
                        "The search provider failed to answer this request.",
                        error_detail=f"provider status {response.status_code}",
                    )
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise _bad_body("provider body is content-encoded")
                return await _read_capped(response)


async def get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str],
    extra_headers: dict[str, str] | None = None,
    timeout_s: float,
) -> dict[str, Any]:
    """GET ``url`` and return the JSON object, or raise ``WebSearchError`` (never relaying
    provider text)."""
    headers = {**base_headers("application/json"), **(extra_headers or {})}
    try:
        raw = await _get(client, url, params, headers, timeout_s)
    except (TimeoutError, httpx.TimeoutException):
        raise WebSearchError(
            "web_search_provider_timeout",
            504,
            "The search provider did not answer in time.",
            error_detail=f"no answer within web_search_provider_timeout_s={timeout_s:g}",
        ) from None
    except httpx.HTTPError as exc:
        raise WebSearchError(
            "web_search_provider_error",
            502,
            "The search provider cannot be reached.",
            error_detail=f"provider request failed: {type(exc).__name__}",
        ) from None
    try:
        document = json.loads(raw)
    except ValueError:
        raise _bad_body("provider body is not JSON") from None
    if not isinstance(document, dict):
        raise _bad_body("provider body is not a JSON object")
    return document


def cap_results(
    rows: Any, keys: tuple[str, str, str], *, max_results: int
) -> list[SearchResult]:
    """The first ``max_results`` usable rows. ``keys`` names the (title, url, snippet) fields
    of a row. Text is cut to its cap, a URL over its cap is DROPPED (never cut), a row whose
    fields are not text is dropped."""
    if not isinstance(rows, list):
        raise _bad_body("provider results are not a list")
    title_key, url_key, snippet_key = keys
    kept: list[SearchResult] = []
    for row in rows:
        if len(kept) >= max_results:
            break
        if not isinstance(row, dict):
            continue
        title, url, snippet = row.get(title_key), row.get(url_key), row.get(snippet_key)
        if not (
            isinstance(url, str)
            and url
            and len(url) <= URL_CHARS
            and isinstance(title, str)
            and isinstance(snippet, str)
        ):
            continue
        kept.append(SearchResult(title[:TITLE_CHARS], url, snippet[:SNIPPET_CHARS]))
    return kept
