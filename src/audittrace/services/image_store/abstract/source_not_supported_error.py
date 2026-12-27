"""A URI of a scheme this family does not serve."""

from __future__ import annotations


class SourceNotSupportedError(ValueError):
    """The scheme is named so the caller can say why."""

    def __init__(self, scheme: str) -> None:
        super().__init__(f"source scheme {scheme!r} is not supported")
