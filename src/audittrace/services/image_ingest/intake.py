"""The intake of one request: check, reserve, quarantine, audit, enqueue."""

from __future__ import annotations

import dataclasses
import logging
import time
from typing import Any

from audittrace import telemetry
from audittrace.config import Settings
from audittrace.services.image_ingest import audit_row, intake_items, intake_rows
from audittrace.services.image_ingest.audit_not_stored import AuditNotStoredError
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.effective_policy import EffectivePolicy
from audittrace.services.image_ingest.formats import MIME_OF_KIND
from audittrace.services.image_ingest.gates import intake_gate
from audittrace.services.image_store.sources import reader as sources_reader
from audittrace.services.image_store.sources.effective import row_fields
from audittrace.services.image_store.sources.schema import BUILTIN_NAME
from audittrace.services.scan_request_publisher import ScanRequestEnvelope

logger = logging.getLogger(__name__)


async def _commit(checked: CheckedFile, user_id: str) -> ScanRequestEnvelope | None:
    """Complete the staged original; None when the store did not take it."""
    staged = checked.staged
    if staged is None or not await staged.commit():
        return None
    return ScanRequestEnvelope(
        scan_id=str(checked.image_id),
        user_id=user_id,
        trace_id=telemetry.current_trace_id_hex() or "",
        object_uri=staged.uri,
        object_sha256=str(checked.sha256),
        size_bytes=checked.size,
        claimed_content_type=MIME_OF_KIND[str(checked.kind)],
        traceparent=_traceparent(),
        pipeline="image",
    )


def _traceparent() -> str:
    from audittrace.routes.memory_upload.handler import (  # noqa: PLC0415
        _current_traceparent,
    )

    return _current_traceparent()[1]


async def admit(
    files: list[CheckedFile],
    *,
    tier: str,
    user_id: str,
    policy: EffectivePolicy,
    settings: Settings,
    session_factory: Any,
    queue: Any,
) -> list[dict[str, Any]]:
    """One item per file read, in upload order. The audit row precedes the answer."""
    with telemetry.start_span("image_ingest.intake", {"image.tier": tier}):
        gate = intake_gate(settings.image_ingest_intake_concurrency)
        snapshot = await sources_reader.READER.current()
        await intake_rows.reserve(
            session_factory,
            files,
            tier=tier,
            user_id=user_id,
            policy=policy,
            source_fields=row_fields(snapshot, BUILTIN_NAME),
            trace_id=telemetry.current_trace_id_hex(),
        )
        envelopes = []
        lost = []
        for checked in files:
            if checked.status != "pending_scan":
                continue  # a staged write of a refused file is aborted by the caller
            async with gate.slot():
                started = time.perf_counter()
                envelope = await _commit(checked, user_id)
                checked.seconds += time.perf_counter() - started
            if envelope is None:
                checked.status, checked.code = "failed", "image_pipeline_unavailable"
                lost.append(str(checked.image_id))
            else:
                envelopes.append(envelope)
        await intake_rows.fail(session_factory, lost)
        await _audit(files, envelopes, user_id, tier, session_factory)
        for plain in envelopes:
            envelope = dataclasses.replace(plain, keep_original=policy.keep_original)
            if queue is None:
                logger.warning(
                    "image_ingest.no_queue",
                    extra=intake_items.log_ids(user_id, envelope.scan_id),
                )
            else:
                await queue.put(envelope)
        params = {
            "max_pixels": settings.image_ingest_max_pixels,
            "max_items": intake_rows.cap_of(policy, tier),
        }
        for checked in files:
            intake_items.count(checked, tier)
            logger.info(
                "image_ingest.intake_item",
                extra={
                    **intake_items.log_ids(user_id, checked.image_id),
                    "outcome": checked.status,
                    "code": checked.code,
                },
            )
        return [intake_items.item(checked, tier, params) for checked in files]


async def _audit(
    files: list[CheckedFile],
    envelopes: list[ScanRequestEnvelope],
    user_id: str,
    tier: str,
    session_factory: Any,
) -> None:
    for checked in files:
        media = None
        if checked.sha256 is not None:
            media = {"sha256": checked.sha256, "bytes": checked.size}
        stored = await audit_row.write_row(
            user_id,
            question=f"image intake {tier} {checked.status} {checked.image_id or ''}",
            failure_code=checked.code,
            input_media=media,
        )
        if not stored:
            await intake_rows.fail(session_factory, [e.scan_id for e in envelopes])
            logger.error(
                "image_ingest.audit_not_stored",
                extra=intake_items.log_ids(user_id, checked.image_id),
            )
            raise AuditNotStoredError
