"""The object keys of an intake. No client name is part of any of them."""

from __future__ import annotations

ORIGINAL_LEAF = "original"


def image_quarantine_key(user_id: str, scan_id: str) -> str:
    """``quarantine/{user}/{scan_id}/original``."""
    return f"quarantine/{user_id}/{scan_id}/{ORIGINAL_LEAF}"
