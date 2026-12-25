"""The closed vocabulary of a runtime-config read (ADDENDUM-1 section 4.1)."""

from __future__ import annotations

VALID = "valid"
MISSING = "missing"
UNREADABLE = "unreadable"
INVALID_JSON = "invalid_json"
INVALID_SCHEMA = "invalid_schema"
TOO_LARGE = "too_large"
STALE = "stale"

#: Every state of the object maps to exactly one of these. Only ``VALID`` carries a value:
#: every other outcome is the caller's fail-safe.
OUTCOMES: tuple[str, ...] = (
    VALID,
    MISSING,
    UNREADABLE,
    INVALID_JSON,
    INVALID_SCHEMA,
    TOO_LARGE,
    STALE,
)
