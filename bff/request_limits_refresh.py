"""Fetch the request limits from the memory server and keep them fresh (IR-1 ADDENDUM-5, -6).

One GET every ``request_limits_refresh_seconds``, on a client of its OWN: the refresh never
waits for an upstream place that user traffic holds (ADDENDUM-6 B2). Nothing ends the
loop: every failure is logged with its stack and retried, sooner than the period.

What is adopted (ADDENDUM-6 S2):

* outcome ``valid``: the answer as given. Only a valid policy can raise a number;
* any other outcome (no policy, or one the memory server cannot read): field by field the
  LOWER of what is in force and what was answered, so a missing, broken or unreachable
  policy never lifts a limit. A BFF that has adopted nothing yet has the defaults in force;
* no usable answer at all: nothing changes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

import httpx

from bff import request_limits
from bff.config import Settings
from bff.upstream_trust import trust

logger = logging.getLogger(__name__)

#: The one outcome whose limits are the administrator's stored intent.
VALID = "valid"
_FIRST_RETRY_SECONDS = 1.0


async def refresh_once(http_client: httpx.AsyncClient, settings: Settings) -> bool:
    """One fetch. True when a usable answer was applied (changed or not)."""
    url = settings.orchestrator_base_url.rstrip("/") + settings.request_limits_path
    try:
        response = await http_client.get(
            url, timeout=settings.request_limits_timeout_seconds
        )
        response.raise_for_status()
        answer = response.json()
        limits = request_limits.parse(answer["limits"])
        outcome, digest = answer["outcome"], answer.get("sha256")
        if not isinstance(outcome, str):
            raise TypeError("outcome is not a string")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        logger.warning(
            "request_limits.fetch_failed kept_sha256=%s",
            request_limits.sha256(),
            exc_info=True,
        )
        return False
    if outcome == VALID:
        changed = request_limits.adopt(
            limits, digest if isinstance(digest, str) else None
        )
    else:
        if request_limits.sha256() is not None:
            logger.warning(
                "request_limits.policy_not_valid outcome=%s kept_sha256=%s",
                outcome,
                request_limits.sha256(),
            )
        changed = request_limits.adopt(
            request_limits.strictest(request_limits.current(), limits),
            request_limits.sha256(),
        )
    if changed:
        logger.info("request_limits.changed sha256=%s", request_limits.sha256())
    return True


def retry_delay(failures: int, period: float) -> float:
    """The wait before the next fetch: the period, or sooner after a failure."""
    if failures == 0:
        return period
    return float(min(period, _FIRST_RETRY_SECONDS * 2 ** min(failures - 1, 16)))


async def _loop(http_client: httpx.AsyncClient, settings: Settings) -> None:
    failures = 0
    while True:
        try:
            applied = await refresh_once(http_client, settings)
        except Exception:  # noqa: BLE001 - nothing may end the refresh (ADDENDUM-6 B2)
            logger.exception("request_limits.refresh_error")
            applied = False
        failures = 0 if applied else failures + 1
        await asyncio.sleep(
            retry_delay(failures, settings.request_limits_refresh_seconds)
        )


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@contextlib.asynccontextmanager
async def refreshing(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[None]:
    """Keep the limits fresh while the block runs; the client and the task end with it."""
    async with contextlib.AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=transport
                or httpx.AsyncHTTPTransport(
                    verify=trust(settings), limits=httpx.Limits(max_connections=1)
                )
            )
        )
        stack.push_async_callback(_stop, asyncio.create_task(_loop(client, settings)))
        yield
