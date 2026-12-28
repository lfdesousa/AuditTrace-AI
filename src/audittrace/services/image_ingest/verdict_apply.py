"""An image verdict: copy the renditions, write the audit row, move the row."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from audittrace import telemetry
from audittrace.db.models import ImageItem
from audittrace.db.rls import bound_user_id
from audittrace.services.image_ingest import (
    audit_row,
    failure_classes,
    metric,
    settle,
)
from audittrace.services.image_ingest.audit_not_stored import AuditNotStoredError
from audittrace.services.image_ingest.refusal_codes import ITEM_CODES
from audittrace.services.image_ingest.rendition_copy import (
    copy_renditions,
    delete_staged,
)
from audittrace.services.image_ingest.verdict import ImageVerdict

logger = logging.getLogger(__name__)


def _refusal_code(code: Any) -> str:
    return code if code in ITEM_CODES else "image_decode_failed"


class ImageVerdictApplier:
    """``staged`` reads and deletes the scanner's objects; ``store_factory`` keeps them."""

    def __init__(
        self,
        *,
        session_factory: Any,
        staged: Any,
        store_factory: Any,
        max_bytes: int,
    ) -> None:
        self._sessions = session_factory
        self._staged = staged
        self._factory = store_factory
        self._max_bytes = max_bytes

    async def apply(self, payload: dict[str, Any]) -> bool:
        """False when the scan is not an image intake of this server."""
        scan_id = str(payload["scan_id"])
        async with self._sessions() as session:
            owner = await session.run_sync(settle.owner_of, scan_id)
        if owner is None:
            return False
        with bound_user_id(owner):
            async with self._sessions() as session:
                row = await session.get(ImageItem, scan_id)
                state = None if row is None else row.state
                tier = None if row is None else row.tier
            if state != "pending_scan":
                # already settled (a redelivery, or the janitor was first)
                await asyncio.to_thread(delete_staged, self._staged, scan_id)
                return True
            # ``settle`` binds the owner itself; this block restores the previous binding
            with telemetry.start_span("image_ingest.store", {"image.id": scan_id}):
                await self._settle(payload, scan_id, owner, str(tier))
        return True

    async def _settle(
        self, payload: dict[str, Any], scan_id: str, owner: str, tier: str
    ) -> None:
        started = time.perf_counter()
        verdict, sha, failure = await self._decide(payload, scan_id, owner, tier)
        media = None
        if verdict.sha256_clean:
            media = {
                "sha256_clean": verdict.sha256_clean,
                "sha256_thumbnail": verdict.sha256_thumbnail,
                "phash": verdict.phash,
            }
        stored = await audit_row.write_row(
            owner,
            question=f"image verdict {verdict.state} {scan_id}",
            failure_code=failure,
            input_media={"sha256": sha} if sha else None,
            output_media=media,
        )
        if not stored:
            raise AuditNotStoredError
        async with self._sessions() as session:
            await session.run_sync(settle.settle_image_verdict, verdict)
        await asyncio.to_thread(delete_staged, self._staged, scan_id)
        outcome = {"stored": "stored", "refused": "refused", "failed": "failed"}.get(
            verdict.state, "scan_rejected"
        )
        labels = {
            "stage": "store",
            "outcome": outcome,
            "tier": tier,
            "format": metric.format_label(verdict.clean_format),
        }
        metric.count_image_ingest(**labels)
        metric.time_stage(time.perf_counter() - started, **labels)
        logger.info(
            "image_ingest.verdict",
            extra={
                "user_id": owner,
                "trace_id": telemetry.current_trace_id_hex(),
                "image_id": scan_id,
                "outcome": verdict.state,
                "code": verdict.refusal_code,
            },
        )

    async def _decide(
        self, payload: dict[str, Any], scan_id: str, owner: str, tier: str
    ) -> tuple[ImageVerdict, str | None, str | None]:
        """The verdict, the original's hash and the audit failure class (None: kept)."""
        kind = payload["kind"]
        if kind == "rejected":
            rejected = ImageVerdict(scan_id, "rejected_malware")
            return rejected, None, failure_classes.MALWARE
        if kind != "clean" or not isinstance(payload.get("image"), dict):
            failed = ImageVerdict(scan_id, "scan_failed")
            return failed, None, failure_classes.SCAN_FAILED
        block = payload["image"]
        sha = block.get("sha256_original") or None
        if block.get("outcome") != "sanitised":
            code = _refusal_code(block.get("code"))
            return ImageVerdict.refused(scan_id, code), sha, code
        copied = await asyncio.to_thread(
            copy_renditions,
            self._staged,
            self._factory,
            image_id=scan_id,
            tier=tier,
            owner=owner,
            clean_format=str(block.get("clean_format")),
            sha256_clean=str(block.get("sha256_clean")),
            sha256_thumbnail=str(block.get("sha256_thumbnail")),
            limit=self._max_bytes,
        )
        if copied is None:
            failed = ImageVerdict(scan_id, "scan_failed")
            return failed, sha, failure_classes.RENDITION_MISMATCH
        uri, size = copied
        return (
            ImageVerdict(
                scan_id,
                "stored",
                detected_format=str(block.get("detected_format") or "") or None,
                clean_format=str(block.get("clean_format")),
                width=int(block.get("width") or 0),
                height=int(block.get("height") or 0),
                sha256_clean=str(block.get("sha256_clean")),
                sha256_thumbnail=str(block.get("sha256_thumbnail")),
                phash=str(block.get("phash") or "") or None,
                bytes_clean=size,
                source_uri=uri,
                warnings=tuple(str(w) for w in block.get("warnings") or ()),
            ),
            sha,
            None,
        )
