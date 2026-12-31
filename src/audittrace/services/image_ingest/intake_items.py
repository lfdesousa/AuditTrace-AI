"""The answer item, the count and the log ids of one file."""

from __future__ import annotations

from typing import Any

from audittrace import telemetry
from audittrace.services.image_ingest import metric
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.refusal_messages import message_for


def log_ids(user_id: str, image_id: str | None) -> dict[str, str | None]:
    """The three identifiers every line of the stage carries."""
    return {
        "user_id": user_id,
        "trace_id": telemetry.current_trace_id_hex(),
        "image_id": image_id,
    }


def item(checked: CheckedFile, tier: str, params: dict[str, int]) -> dict[str, Any]:
    """The seven keys of one answer item."""
    return {
        "index": checked.index,
        "image_id": checked.image_id,
        "status": checked.status,
        "tier": tier,
        "sha256_original": checked.sha256,
        "code": checked.code,
        "message": None
        if checked.code is None
        else message_for(checked.code, **params),
    }


def count(checked: CheckedFile, tier: str) -> None:
    """Count and time the file at the intake stage."""
    labels = {
        "stage": "intake",
        "outcome": "accepted" if checked.status == "pending_scan" else "refused",
        "tier": tier,
        "format": metric.format_label(checked.kind),
    }
    metric.count_image_ingest(**labels)
    metric.time_stage(checked.seconds, **labels)
