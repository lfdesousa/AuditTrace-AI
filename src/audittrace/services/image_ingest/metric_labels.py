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
FORMATS: frozenset[str] = frozenset({"gif", "jpeg", "png", "tiff", "webp", "none"})
