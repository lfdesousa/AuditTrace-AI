"""The ONE page-fetch path, used by the memory server (``LocalPageFetcher``) and by the
fetcher app (spec section 5, ADDENDUM-1 S1 and S5, ADDENDUM-2 sections 5 and 6).

Rules, in order, for the URL and again for every redirect hop: spec 5.1 (``url_rules``),
then the address rule on EVERY address the name resolves to (``resolver.address_refused``).
The connection goes to the validated address (``dial_address``, identity in production:
no second lookup) with the host name as ``Host`` and as SNI. Redirects are never followed by
the client. The body is read WHILE streaming under the byte cap; the response headers are
checked before it (status, ``Content-Encoding``, content type). One deadline per page
covers the resolution, every hop and the body. Text extraction and hashing run off the loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from typing import Any
from urllib.parse import urljoin

import httpx
from opentelemetry.instrumentation.utils import suppress_http_instrumentation

from audittrace.services.web_search import page_text, resolver, url_rules
from audittrace.services.web_search.fetch_limits import FetchLimits
from audittrace.services.web_search.headers import base_headers
from audittrace.services.web_search.page_record import PageRecord
from audittrace.services.web_search.url_target import UrlTarget

MAX_REDIRECTS = 3
_ACCEPTED_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9"
_DETAIL_CHARS = 100


def dial_address(address: str, port: int) -> tuple[str, int]:
    """Where the socket goes for a VALIDATED address. Identity in production: the name is
    never looked up again. A seam only so a test can reach a loopback fake."""
    return address, port


def _refused(code: str, detail: str | None = None, **fields: Any) -> PageRecord:
    return PageRecord(fetch=code, detail=detail, **fields)


async def _validated_address(target: UrlTarget) -> str | None:
    """The first address of the name, or None when ANY answer is refused (or none came)."""
    addresses = await resolver.resolve_host(target.host, target.port)
    if not addresses or any(resolver.address_refused(a) for a in addresses):
        return None
    return addresses[0]


def _origin_url(address: str, port: int, target: UrlTarget) -> str:
    dial_host, dial_port = dial_address(address, port)
    shown = f"[{dial_host}]" if ":" in dial_host else dial_host
    return f"{target.scheme}://{shown}:{dial_port}{target.request_target}"


async def _read_capped(response: httpx.Response, max_bytes: int) -> tuple[bytes, bool]:
    """The first ``max_bytes`` bytes and whether more arrived; stops reading at the cap."""
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > max_bytes:
            return bytes(body[:max_bytes]), True
    return bytes(body), False


async def _hop(
    client: httpx.AsyncClient,
    url: str,
    hosts: Collection[str],
    limits: FetchLimits,
    redirects: int,
) -> PageRecord | str:
    """One request. A ``PageRecord`` is final; a ``str`` is the next URL to take."""
    target, refusal = url_rules.check_url(url, hosts, allow_http=limits.allow_http)
    if target is None or refusal is not None:
        return _refused(refusal or "refused_url", final_url=url, redirects=redirects)
    address = await _validated_address(target)
    if address is None:
        return _refused("refused_address", final_url=url, redirects=redirects)
    headers = {**base_headers(_ACCEPT), "Host": target.host}
    with suppress_http_instrumentation():
        async with client.stream(
            "GET",
            _origin_url(address, target.port, target),
            headers=headers,
            extensions={"sni_hostname": target.host},
            timeout=limits.page_timeout_s,
        ) as response:
            return await _answer(response, url, address, limits, redirects, hosts)


async def _answer(
    response: httpx.Response,
    url: str,
    address: str,
    limits: FetchLimits,
    redirects: int,
    hosts: Collection[str],
) -> PageRecord | str:
    status = response.status_code
    common = {"final_url": url, "redirects": redirects, "status": status}
    if status in _REDIRECT_STATUSES and response.headers.get("location"):
        return urljoin(url, response.headers["location"])
    if not 200 <= status < 300:
        return _refused(
            "http_error", f"http status {status}", address=address, **common
        )
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding != "identity":
        return _refused(
            "refused_content_type",
            f"content-encoding: {encoding}"[:_DETAIL_CHARS],
            address=address,
            **common,
        )
    content_type = response.headers.get("content-type", "")
    if content_type.split(";")[0].strip().lower() not in _ACCEPTED_TYPES:
        return _refused(
            "refused_content_type",
            f"content-type: {content_type}"[:_DETAIL_CHARS],
            address=address,
            **common,
        )
    body, truncated = await _read_capped(response, limits.max_bytes)
    digest = await asyncio.to_thread(
        page_text.digest_page, body, content_type, limits.excerpt_chars
    )
    return PageRecord(
        fetch="fetched",
        final_url=url,
        redirects=redirects,
        status=status,
        content_type=content_type,
        bytes=len(body),
        truncated=truncated,
        sha256=digest.sha256,
        excerpt=digest.excerpt,
        excerpt_chars=len(digest.excerpt),
        excerpt_sha256=digest.excerpt_sha256,
        address=address,
    )


async def _follow(
    client: httpx.AsyncClient,
    url: str,
    hosts: Collection[str],
    limits: FetchLimits,
) -> PageRecord:
    redirects = 0
    while True:
        outcome = await _hop(client, url, hosts, limits, redirects)
        if isinstance(outcome, PageRecord):
            if (
                redirects
                and outcome.fetch.startswith("refused_")
                and outcome.fetch != "refused_content_type"
            ):
                return _refused(
                    "refused_redirect",
                    f"redirect refused: {outcome.fetch}",
                    final_url=outcome.final_url,
                    redirects=redirects,
                )
            return outcome
        redirects += 1
        if redirects > MAX_REDIRECTS:
            return _refused(
                "refused_redirect",
                f"more than {MAX_REDIRECTS} redirects",
                final_url=url,
                redirects=redirects,
            )
        url = outcome


async def fetch_page(
    client: httpx.AsyncClient,
    url: str,
    hosts: Collection[str],
    limits: FetchLimits,
) -> PageRecord:
    """Fetch ``url`` under the rules above and answer one :class:`PageRecord`; never raises
    for a page problem (every failure is a closed ``fetch`` code)."""
    try:
        async with asyncio.timeout(limits.page_timeout_s):
            return await _follow(client, url, hosts, limits)
    except (TimeoutError, httpx.TimeoutException):
        return _refused("timeout", "page deadline exceeded")
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as exc:
        return _refused("fetch_error", f"transport failure: {type(exc).__name__}")
