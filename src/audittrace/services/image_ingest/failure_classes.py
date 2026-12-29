"""The closed set of failure classes an ``image_ingest`` audit row may carry.

``None`` (success) is the only other value. Every class fits the column (32).
"""

from __future__ import annotations

from audittrace.services.image_ingest.refusal_codes import ITEM_CODES, REQUEST_CODES

MALWARE = "image_malware_rejected"
SCAN_FAILED = "image_scan_failed"
RENDITION_MISMATCH = "image_rendition_mismatch"
BAD_TIER = "image_bad_tier"
SCOPE_MISSING = "image_scope_missing"
BODY_TIMEOUT = "image_request_body_timeout"
INVALID = "image_request_invalid"
MALFORMED = "image_request_malformed"

FAILURE_CLASSES: frozenset[str] = (
    ITEM_CODES
    | REQUEST_CODES
    | frozenset({MALWARE, SCAN_FAILED, RENDITION_MISMATCH, BAD_TIER, SCOPE_MISSING})
    | frozenset({BODY_TIMEOUT, INVALID, MALFORMED})
)
