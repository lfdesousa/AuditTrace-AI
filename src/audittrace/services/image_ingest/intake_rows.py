"""The rows of an accepted file, reserved under the cap, and failing them again."""

from __future__ import annotations

import time
import uuid
from typing import Any

from audittrace.db.models import ImageItem, ImageScanTracking
from audittrace.services.image_ingest import limits, settle
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.effective_policy import EffectivePolicy
from audittrace.services.image_ingest.verdict import ImageVerdict


def cap_of(policy: EffectivePolicy, tier: str) -> int:
    """The number of images this scope may hold."""
    if tier == "corpus":
        return policy.corpus_max_items
    return policy.private_max_items_per_owner


async def reserve(
    session_factory: Any,
    files: list[CheckedFile],
    *,
    tier: str,
    user_id: str,
    policy: EffectivePolicy,
    source_fields: dict[str, Any],
    trace_id: str | None,
) -> None:
    """Count under the lock, then insert the rows of the files that still fit."""
    async with session_factory() as session:
        live = await limits.count_live(session, tier, user_id)
        free = max(cap_of(policy, tier) - live, 0)
        now = int(time.time() * 1000)
        accepted = []
        for checked in files:
            if checked.code is not None:
                continue
            if free == 0:
                checked.code = "image_limit_reached"
                continue
            free -= 1
            staged = checked.staged  # its id is part of the object key
            checked.image_id = staged.image_id if staged else str(uuid.uuid4())
            checked.status = "pending_scan"
            session.add(
                ImageItem(
                    id=checked.image_id,
                    owner_user_id=user_id,
                    tier=tier,
                    state="pending_scan",
                    policy_sha256=policy.sha256,
                    sha256_original=checked.sha256,
                    detected_format=checked.kind,
                    bytes_original=checked.size,
                    trace_id=trace_id,
                    created_at_ms=now,
                    modified_at_ms=now,
                    index_attempts=0,
                    **source_fields,
                )
            )
            accepted.append(checked.image_id)
        await session.flush()
        for image_id in accepted:
            session.add(
                ImageScanTracking(
                    scan_id=image_id, owner_user_id=user_id, created_at_ms=now
                )
            )
        await session.commit()


async def fail(session_factory: Any, image_ids: list[str]) -> None:
    """Mark pending rows failed: the pipeline did not take them."""
    for image_id in image_ids:
        verdict = ImageVerdict.refused(image_id, "image_pipeline_unavailable")
        async with session_factory() as session:
            await session.run_sync(settle.update_image_row, verdict)
