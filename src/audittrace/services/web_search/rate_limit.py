"""The per-user hourly limit of web searches (ADDENDUM-1 Q7), on Redis.

Key ``audittrace:web-search:rate:<sub>``: ``SET key 0 EX 3600 NX``, ``INCR``, ``TTL``; a key
without a TTL gets one (an ``INCR`` on an expired key leaves ``-1``). The count is atomic
across replicas. Over the limit: 429 with ``Retry-After`` = the TTL. Redis unreachable: FAIL
CLOSED, 503. The order of the route (400, 501, THEN the limiter) is the caller's.

The memory-server Redis ACL grants ``+incr`` and NOT ``+incrby``, and redis-py's ``incr()``
puts ``INCRBY`` on the wire; the limiter therefore sends ``INCR`` itself through
``execute_command``. ``tests/test_redis_wire_commands_vs_acl.py`` pins every wire command
of every memory-server Redis client against the grant parsed from the chart overlays.
"""

from __future__ import annotations

import logging
from typing import Any

from redis.exceptions import RedisError

from audittrace import telemetry
from audittrace.services.web_search.errors import WebSearchError

logger = logging.getLogger(__name__)

WINDOW_S = 3600
KEY_PREFIX = "audittrace:web-search:rate:"


def build_redis() -> Any:
    """The process-wide async Redis client (a seam: tests hand an in-memory one)."""
    from audittrace.services.async_persist import get_async_persist_redis

    return get_async_persist_redis()


async def spend(user_id: str, limit: int) -> None:
    """Spend one search of ``user_id``'s hour, or raise ``WebSearchError`` (429 or 503)."""
    key = f"{KEY_PREFIX}{user_id}"
    try:
        redis = build_redis()
        await redis.set(key, 0, ex=WINDOW_S, nx=True)
        used = int(await redis.execute_command("INCR", key))
        ttl = int(await redis.ttl(key))
        if ttl < 0:
            await redis.expire(key, WINDOW_S)
            ttl = WINDOW_S
    except (RedisError, OSError):
        logger.error(
            "web search rate limiter failed closed (503): user_id=%s trace_id=%s",
            user_id,
            telemetry.current_trace_id_hex() or "",
            exc_info=True,
        )
        raise WebSearchError(
            "web_search_rate_unavailable",
            503,
            "The search limit cannot be checked right now; no search was made.",
            error_detail="the rate limiter is unreachable",
        ) from None
    if used > limit:
        raise WebSearchError(
            "web_search_rate_limited",
            429,
            "Too many searches this hour; try again later.",
            error_detail=f"more than {limit} searches in one hour",
            retry_after=ttl,
        )
