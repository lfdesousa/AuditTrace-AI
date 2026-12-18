"""The shape of a SearXNG engine name and the bound of a list of them (ADDENDUM-4)."""

from __future__ import annotations

import re
from typing import Any

MAX_ENGINES = 32
_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,62}[A-Za-z0-9])?$")


def engine_list(value: Any) -> tuple[str, ...]:
    """A non-empty list of at most ``MAX_ENGINES`` distinct names, or ``ValueError``."""
    if not isinstance(value, (list, tuple)) or not 0 < len(value) <= MAX_ENGINES:
        raise ValueError("engines must be a list of 1 to 32 names")
    for name in value:
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError("engines holds a value that is not an engine name")
    if len(set(value)) != len(value):
        raise ValueError("engines holds a duplicate")
    return tuple(value)
