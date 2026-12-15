"""The page stage of a search: read the first pages of the results under the read policy,
inside what is left of the total deadline, and shape the stored/answered entries
(spec 5, 6; ADDENDUM-1 S5)."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import time
from typing import Any

from audittrace import telemetry
from audittrace.services.web_search import metric
from audittrace.services.web_search.page_record import PageRecord
from audittrace.services.web_search.page_source import PageFetcher
from audittrace.services.web_search.read_policy import ReadPolicy
from audittrace.services.web_search.search_result import SearchResult

TOTAL_DEADLINE = "total deadline exceeded"


async def _read_one(
    fetcher: PageFetcher, result: SearchResult, policy: ReadPolicy
) -> PageRecord:
    with telemetry.start_span("web_search.fetch"):
        record = await fetcher.fetch(result.url, policy.fetch_hosts())
        telemetry.set_current_span_attributes(
            {
                "audittrace.web_search.fetch": record.fetch,
                "audittrace.web_search.bytes": record.bytes,
            }
        )
    metric.record_search("fetch", record.fetch)
    return record


async def read_pages(
    fetcher: PageFetcher,
    results: list[SearchResult],
    policy: ReadPolicy,
    *,
    count: int,
    deadline: float,
) -> list[PageRecord]:
    """The records of the first ``count`` results, in rank order, read concurrently. Nothing
    is requested unless the policy reads pages. A page still running at ``deadline``
    (a ``time.monotonic()`` value) is cancelled and recorded as a timeout."""
    chosen = results[:count] if policy.reads_pages else []
    tasks = [asyncio.create_task(_read_one(fetcher, r, policy)) for r in chosen]
    if not tasks:
        return []
    try:
        _done, pending = await asyncio.wait(
            tasks, timeout=max(deadline - time.monotonic(), 0)
        )
    except asyncio.CancelledError:
        for task in tasks:
            task.cancel()
        raise
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    records: list[PageRecord] = []
    for task in tasks:
        if task in pending:
            metric.record_search("fetch", "timeout")
            records.append(PageRecord(fetch="timeout", detail=TOTAL_DEADLINE))
        else:
            records.append(task.result())
    return records


def cap_excerpts(records: list[PageRecord], *, total_chars: int) -> list[PageRecord]:
    """Cut the excerpts so that, in rank order, they hold at most ``total_chars``."""
    left = total_chars
    capped: list[PageRecord] = []
    for record in records:
        excerpt = record.excerpt[: max(left, 0)]
        left -= len(excerpt)
        if excerpt != record.excerpt:
            record = dataclasses.replace(
                record,
                excerpt=excerpt,
                excerpt_chars=len(excerpt),
                excerpt_sha256=hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
            )
        capped.append(record)
    return capped


def page_entry(rank: int, url: str, record: PageRecord) -> dict[str, Any]:
    """The ``pages[]`` entry (the excerpt itself is only in the model context)."""
    return {
        "rank": rank,
        "url": url,
        "final_url": record.final_url,
        "redirects": record.redirects,
        "status": record.status,
        "content_type": record.content_type,
        "bytes": record.bytes,
        "truncated": record.truncated,
        "sha256": record.sha256,
        "excerpt_chars": record.excerpt_chars,
        "excerpt_sha256": record.excerpt_sha256,
        "fetch": record.fetch,
        "detail": record.detail,
        "address": record.address,
    }
