"""The request limits the BFF applies, as the runtime policy gives them (IR-1 ADDENDUM-5).

Every size ceiling, deadline and in-flight number of the BFF is a field of ONE value,
read here at the moment of use. The built-in defaults apply until the memory server
has answered; after that the last policy it gave stays in force (``adopt``).
No limit is a setting, an environment variable or a chart value.
"""

from __future__ import annotations

import dataclasses
from typing import Any


class RequestLimitsError(ValueError):
    """The document is not a usable set of limits."""


@dataclasses.dataclass(frozen=True, slots=True)
class RequestLimits:
    """The BFF's share of the request-limits policy. Defaults are the ruled numbers."""

    memory_max_body_bytes: int = 68_157_440
    json_max_body_bytes: int = 26_214_400
    console_files_max_body_bytes: int = 5_242_880
    image_request_max_bytes: int = 51_048_576
    body_idle_timeout_seconds: int = 30
    body_total_timeout_seconds: int = 330
    max_bodies_in_flight: int = 64
    max_bodies_in_flight_per_user: int = 8
    image_uploads_in_flight_per_user: int = 2
    upstream_max_connections: int = 100
    upstream_acquire_timeout_seconds: int = 5
    console_discard_timeout_seconds: int = 30
    console_discard_max_bytes: int = 204_194_304


DEFAULTS = RequestLimits()
FIELDS = tuple(field.name for field in dataclasses.fields(RequestLimits))

_current: RequestLimits = DEFAULTS
_sha256: str | None = None


def parse(document: Any) -> RequestLimits:
    """The limits of an ``effective`` answer: every field present, each an integer."""
    if not isinstance(document, dict):
        raise RequestLimitsError("limits is not an object")
    values = {}
    for name in FIELDS:
        value = document.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise RequestLimitsError(f"{name} is not a positive integer")
        values[name] = value
    return RequestLimits(**values)


def strictest(one: RequestLimits, other: RequestLimits) -> RequestLimits:
    """Field by field the lower number: every field is a ceiling, a deadline or a count."""
    return RequestLimits(
        **{name: min(getattr(one, name), getattr(other, name)) for name in FIELDS}
    )


def current() -> RequestLimits:
    """The limits in force now."""
    return _current


def sha256() -> str | None:
    """The identity of the policy in force; None while the defaults apply."""
    return _sha256


def adopt(limits: RequestLimits, sha256: str | None) -> bool:
    """Put ``limits`` in force. True when anything changed."""
    global _current, _sha256
    changed = (limits, sha256) != (_current, _sha256)
    _current, _sha256 = limits, sha256
    return changed


def reset_for_tests() -> None:
    adopt(DEFAULTS, None)
