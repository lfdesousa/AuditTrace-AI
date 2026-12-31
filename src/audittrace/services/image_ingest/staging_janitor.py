"""Scans that never got a verdict: drop the staged objects and fail the row."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import select

from audittrace.db.models import ImageItem, ImageScanTracking
from audittrace.db.rls import bound_user_id
from audittrace.services.image_ingest import audit_row, settle
from audittrace.services.image_ingest.verdict import ImageVerdict

logger = logging.getLogger(__name__)

STAGING_PREFIX = "images-staging/"


def staged_keys(scan_id: str) -> tuple[str, str]:
    """The two fixed staged names of a scan."""
    return (f"{STAGING_PREFIX}{scan_id}/clean", f"{STAGING_PREFIX}{scan_id}/thumbnail")


class StagingJanitor:
    """``staged`` deletes one staged object by key."""

    def __init__(
        self,
        *,
        session_factory: Any,
        staged: Any,
        grace_seconds: int,
        interval_seconds: int,
    ) -> None:
        self._sessions = session_factory
        self._staged = staged
        self._grace = grace_seconds
        self._interval = interval_seconds

    async def sweep_once(self, now_ms: int | None = None) -> int:
        """Fail every unsettled scan older than the grace period."""
        cutoff = (now_ms or int(time.time() * 1000)) - self._grace * 1000
        query = select(
            ImageScanTracking.scan_id, ImageScanTracking.owner_user_id
        ).where(
            ImageScanTracking.settled_at_ms.is_(None),
            ImageScanTracking.created_at_ms < cutoff,
        )
        async with self._sessions() as session:
            stale = (await session.execute(query)).all()
        for scan_id, owner in stale:
            for key in staged_keys(scan_id):
                await asyncio.to_thread(self._staged.delete, key)
            with bound_user_id(owner):
                if not await self._fail(scan_id, owner):
                    continue
            logger.warning(
                "image_ingest.abandoned",
                extra={"user_id": owner, "trace_id": None, "image_id": scan_id},
            )
        return len(stale)

    async def _fail(self, scan_id: str, owner: str) -> bool:
        """Audit, then settle. False leaves the scan open for the next sweep."""
        verdict = ImageVerdict.refused(scan_id, "image_pipeline_unavailable")
        async with self._sessions() as session:
            row = await session.get(ImageItem, scan_id)
            pending = row is not None and row.state == "pending_scan"
        if pending and not await audit_row.write_row(
            owner,
            question=f"image janitor failed {scan_id}",
            failure_code=verdict.refusal_code,
        ):
            logger.error(
                "image_ingest.audit_not_stored",
                extra={"user_id": owner, "trace_id": None, "image_id": scan_id},
            )
            return False
        async with self._sessions() as session:
            await session.run_sync(settle.update_image_row, verdict)
        return True

    async def run(self) -> None:
        """Sweep forever; a failed sweep is logged and tried again."""
        while True:
            try:
                await self.sweep_once()
            except Exception:  # noqa: BLE001 - the loop must survive
                logger.exception(
                    "image_ingest.sweep_failed",
                    extra={"user_id": None, "trace_id": None, "image_id": None},
                )
            await asyncio.sleep(self._interval)
