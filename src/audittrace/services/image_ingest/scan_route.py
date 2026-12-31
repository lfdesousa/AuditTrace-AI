"""Which routing key a scan request of each pipeline is published with."""

from __future__ import annotations

from audittrace.config import Settings, get_settings


def routing_key_for(pipeline: str, settings: Settings | None = None) -> str:
    """``image`` and ``document`` only; anything else is a programming error."""
    current = settings or get_settings()
    if pipeline == "image":
        return current.scan_image_routing_key
    if pipeline == "document":
        return current.scan_request_routing_key
    raise ValueError(f"unknown scan pipeline: {pipeline!r}")
