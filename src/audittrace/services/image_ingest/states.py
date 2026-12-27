"""The closed set of states of an image row."""

from __future__ import annotations

IMAGE_INGEST_STATES: frozenset[str] = frozenset(
    {
        "pending_scan",
        "refused",
        "rejected_malware",
        "scan_failed",
        "scan_unrecoverable",
        "stored",
        "failed",
    }
)
#: The state the indexer picks up.
PICKUP_STATE = "stored"


def state_for_code(code: str) -> str:
    """An unavailable pipeline is a failure; every other code is a refusal."""
    return "failed" if code == "image_pipeline_unavailable" else "refused"
