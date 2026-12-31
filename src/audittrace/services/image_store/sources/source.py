"""One configured source."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ImageSource:
    """``credential_ref`` names a vault path; it is never a secret or a URL."""

    name: str
    scheme: str
    enabled: bool
    params: Mapping[str, Any]
    credential_ref: str
