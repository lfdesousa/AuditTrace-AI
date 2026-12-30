"""The runtime-config reader (ADDENDUM-1 section 4.1, ADDENDUM-2 section 3).

``RuntimeConfigReader(key, schema, max_bytes=...)``: ``await reader.current()`` answers a
:class:`ConfigSnapshot` and asks the store at most once per ``refresh_s``. An unchanged ETag
is not read again; a changed, missing, invalid or oversized object applies at the next
refresh. Only a STORE FAILURE keeps the last ``valid`` snapshot, and only while the last
successful check is at most ``max_stale_s`` old (then ``stale``). The reader holds no
fallback: every outcome but ``valid`` is the caller's fail-safe. Store calls run on a worker
thread (``asyncio.to_thread``); one refresh runs at a time, also for the first call.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import logging
import time
from collections.abc import Callable
from typing import TypeVar

from audittrace.services.runtime_config import outcomes, store
from audittrace.services.runtime_config.decode import decode
from audittrace.services.runtime_config.schema import ConfigSchema
from audittrace.services.runtime_config.snapshot import ConfigSnapshot

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: The time source. A module seam so a test moves time without waiting (no wall clock).
clock: Callable[[], float] = time.monotonic


class RuntimeConfigReader[T]:
    def __init__(
        self,
        key: str,
        schema: ConfigSchema[T],
        *,
        max_bytes: int,
        refresh_s: float = 60,
        max_stale_s: float = 300,
    ) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be at least 1")
        if max_stale_s < refresh_s:
            raise ValueError("max_stale_s must not be below refresh_s")
        self.key = key
        self.schema = schema
        self.max_bytes = max_bytes
        self.refresh_s = refresh_s
        self.max_stale_s = max_stale_s
        self.reset()

    def reset(self) -> None:
        """Forget everything read so far: the next ``current()`` asks the store."""
        self._checked_at: float | None = None
        self._ok_at: float | None = None
        self._doc: ConfigSnapshot[T] | None = None
        self._logged: tuple[str, str | None] | None = None
        self._served: ConfigSnapshot[T] | None = None
        self._lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None

    def _lock_here(self) -> asyncio.Lock:
        """One lock per running loop: a lock that has waited is bound to its loop."""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock[0] is not loop:
            self._lock = (loop, asyncio.Lock())
        return self._lock[1]

    def _fresh(self) -> bool:
        return (
            self._checked_at is not None
            and self._served is not None
            and clock() - self._checked_at < self.refresh_s
        )

    async def current(self, *, fresh: bool = False) -> ConfigSnapshot[T]:
        """The snapshot in force; with ``fresh`` the store is asked now, whatever
        the age of the last check."""
        if not fresh and self._fresh():
            return self._aged()
        async with self._lock_here():
            # The second look: callers that waited on the lock find the refresh done.
            if fresh or not self._fresh():
                now = clock()
                self._served = await self._refresh(now)
                self._checked_at = now
            return self._aged()

    async def stored(self) -> ConfigSnapshot[T]:
        """What the store holds now, for a write that names what it replaces. A cached
        copy is never that: when the store does not answer, the snapshot is
        ``unreadable``, with no value and no hash."""
        snapshot = await self.current(fresh=True)
        if snapshot.served_from_cache:
            return self._snapshot(outcomes.UNREADABLE)
        return snapshot

    def _aged(self) -> ConfigSnapshot[T]:
        """The snapshot to serve between two checks. One served from the cache after a failed
        check is dropped to ``stale`` the moment the last successful check is older than
        ``max_stale_s``, not only at the next check."""
        served = self._served
        assert served is not None
        if (
            served.served_from_cache
            and self._ok_at is not None
            and clock() - self._ok_at > self.max_stale_s
        ):
            served = self._served = self._snapshot(outcomes.STALE)
        return served

    async def _refresh(self, now: float) -> ConfigSnapshot[T]:
        try:
            etag = await asyncio.to_thread(store.stat_object, self.key)
            if etag is None:
                self._doc = self._snapshot(outcomes.MISSING)
            elif self._doc is None or self._doc.etag != etag:
                data = await asyncio.to_thread(
                    store.read_object, self.key, self.max_bytes
                )
                self._doc = self._parse(data, etag)
        except Exception as exc:  # noqa: BLE001 - any store failure is one outcome
            return self._store_failed(now, exc)
        self._ok_at = now
        self._log_identity(self._doc)
        return self._doc

    def _store_failed(self, now: float, exc: Exception) -> ConfigSnapshot[T]:
        logger.warning(
            "runtime config store check failed",
            extra={"config_key": self.key, "error_type": type(exc).__name__},
        )
        held = self._doc
        if held is None or held.outcome != outcomes.VALID or self._ok_at is None:
            return self._snapshot(outcomes.UNREADABLE)
        if now - self._ok_at <= self.max_stale_s:
            return dataclasses.replace(held, served_from_cache=True)
        return self._snapshot(outcomes.STALE)

    def _parse(self, data: bytes, etag: str) -> ConfigSnapshot[T]:
        if len(data) > self.max_bytes:
            return self._snapshot(outcomes.TOO_LARGE, etag=etag)
        digest = hashlib.sha256(data).hexdigest()
        outcome, value = decode(data, self.schema)
        return self._snapshot(outcome, value=value, sha256=digest, etag=etag)

    @staticmethod
    def _snapshot(
        outcome: str,
        *,
        value: T | None = None,
        sha256: str | None = None,
        etag: str | None = None,
    ) -> ConfigSnapshot[T]:
        return ConfigSnapshot(outcome=outcome, value=value, sha256=sha256, etag=etag)

    def _log_identity(self, doc: ConfigSnapshot[T] | None) -> None:
        """One line per change of identity: old and new hash and the outcome, never content."""
        assert doc is not None
        identity = (doc.outcome, doc.sha256)
        if identity != self._logged:
            logger.info(
                "runtime config identity changed",
                extra={
                    "config_key": self.key,
                    "old_sha256": self._logged[1] if self._logged else None,
                    "new_sha256": doc.sha256,
                    "outcome": doc.outcome,
                },
            )
            self._logged = identity
