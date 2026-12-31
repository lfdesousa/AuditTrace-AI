"""The audit row could not be stored, so nothing may be answered."""

from __future__ import annotations


class AuditNotStoredError(Exception):
    """Raised after the pending rows have been failed."""
