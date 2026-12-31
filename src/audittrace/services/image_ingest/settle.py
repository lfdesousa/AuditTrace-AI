"""Writing a verdict onto its row, under the owner read from the tracking table."""

from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy import update

from audittrace.db.models import ImageItem, ImageScanTracking
from audittrace.db.rls import set_current_user_id
from audittrace.services.image_ingest.verdict import ImageVerdict


def owner_of(session: Any, scan_id: str) -> str | None:
    """The owner of a tracked scan, or None. Ends the read transaction: the next one
    begins with the owner bound."""
    row = session.get(ImageScanTracking, scan_id)
    owner = None if row is None else str(row.owner_user_id)
    session.commit()
    return owner


def update_image_row(session: Any, verdict: ImageVerdict) -> int:
    """Move a ``pending_scan`` row to its end state; any other row is left as it is."""
    now = int(time.time() * 1000)
    values: dict[str, Any] = {
        "state": verdict.state,
        "refusal_code": verdict.refusal_code,
        "modified_at_ms": now,
    }
    for name in (
        "detected_format",
        "clean_format",
        "width",
        "height",
        "sha256_clean",
        "sha256_thumbnail",
        "phash",
        "bytes_clean",
        "source_uri",
    ):
        value = getattr(verdict, name)
        if value is not None:
            values[name] = value
    if verdict.warnings:
        values["warnings"] = json.dumps(list(verdict.warnings))
    changed = session.execute(
        update(ImageItem)
        .where(ImageItem.id == verdict.scan_id, ImageItem.state == "pending_scan")
        .values(**values)
    ).rowcount
    session.execute(
        update(ImageScanTracking)
        .where(ImageScanTracking.scan_id == verdict.scan_id)
        .values(settled_at_ms=now)
    )
    session.commit()
    return int(changed)


def settle_image_verdict(session: Any, verdict: ImageVerdict) -> int:
    """Owner, bind, update. An unknown scan changes nothing."""
    owner = owner_of(session, verdict.scan_id)
    if owner is None:
        return 0
    set_current_user_id(owner)
    return update_image_row(session, verdict)
