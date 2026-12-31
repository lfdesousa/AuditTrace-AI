"""The rules of a model id, shared by the settings (the seed) and the document schema.

No import from the rest of the package: ``audittrace.config`` reads it.
"""

from __future__ import annotations

import unicodedata

MAX_ID_CHARS = 200
MAX_ENTRIES = 64


def is_text(value: object) -> bool:
    """A string with no control character and no lone surrogate (categories Cc, Cs)."""
    return isinstance(value, str) and not any(
        unicodedata.category(char) in ("Cc", "Cs") for char in value
    )


def is_model_id(value: object) -> bool:
    """A trimmed, non-empty string of at most ``MAX_ID_CHARS`` characters."""
    return (
        isinstance(value, str)
        and is_text(value)
        and value == value.strip()
        and 0 < len(value) <= MAX_ID_CHARS
    )
