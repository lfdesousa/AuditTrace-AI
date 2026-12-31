"""The closed label vocabulary of the image-ingest metrics."""

from __future__ import annotations

LABEL_KEYS: frozenset[str] = frozenset({"stage", "outcome", "tier", "format"})
STAGES: frozenset[str] = frozenset(
    {"intake", "scan", "sniff", "reencode", "fingerprint", "store"}
)
OUTCOMES: frozenset[str] = frozenset(
    {"accepted", "refused", "scan_rejected", "sanitised", "stored", "failed"}
)
TIERS: frozenset[str] = frozenset({"private", "corpus"})
#: status -> the audit class of a body refused before the handler ran (closed).
BODY_REFUSALS: dict[int, str] = {
    413: "image_request_too_large",
    408: "image_request_body_timeout",
    422: "image_request_invalid",
    400: "image_request_malformed",
}
FORMATS: frozenset[str] = frozenset({"gif", "jpeg", "png", "tiff", "webp", "none"})
