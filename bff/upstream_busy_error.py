"""Raised when no upstream place came free in time."""

from __future__ import annotations


class UpstreamBusyError(Exception):
    """Every upstream place is taken: the answer is the 503 ``bff_busy``."""
