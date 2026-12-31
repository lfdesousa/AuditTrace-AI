"""The refusal of the registry and the locators."""

from __future__ import annotations


class ImageStoreRefused(ValueError):  # noqa: N818 - the spec names it
    """A value or location that no source may serve."""
