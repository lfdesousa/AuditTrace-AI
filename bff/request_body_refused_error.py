"""Raised inside the body stream when the BFF stops carrying a request body."""

from __future__ import annotations


class RequestBodyRefusedError(Exception):
    """The body stopped arriving (408), or no body place was free (503)."""
