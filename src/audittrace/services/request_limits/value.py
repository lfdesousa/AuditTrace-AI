"""The request limits: every size ceiling, deadline and in-flight number of this chain.

One value for the memory server and for the BFF (which fetches its share of it). The defaults are the
ruled numbers; they apply until an administrator stores a policy (IR-1 ADDENDUM-5).
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True, slots=True)
class RequestLimits:
    """Field order is the order of the policy document."""

    # the BFF: what a request may carry, per class of route
    memory_max_body_bytes: int = 68_157_440
    json_max_body_bytes: int = 26_214_400
    console_files_max_body_bytes: int = 5_242_880
    # the BFF and the memory server: an image upload request
    image_request_max_bytes: int = 51_048_576
    # the BFF: how long a body may take, and how many are in flight
    body_idle_timeout_seconds: int = 30
    body_total_timeout_seconds: int = 330
    max_bodies_in_flight: int = 64
    max_bodies_in_flight_per_user: int = 8
    image_uploads_in_flight_per_user: int = 2
    upstream_max_connections: int = 100
    upstream_acquire_timeout_seconds: int = 5
    # the console's upload route (it asks the BFF): how much of a refused body it reads and drops
    console_discard_timeout_seconds: int = 30
    console_discard_max_bytes: int = 204_194_304
    # the memory server: the image intake
    image_file_max_bytes: int = 25_000_000
    image_max_files: int = 20
    image_max_parts: int = 1_000
    image_request_places: int = 4
    image_body_timeout_seconds: int = 300
    # the model catalogue: the size of a written document, how often it is read again,
    # how long a failing store may be served from, how long a first request waits
    model_catalogue_max_bytes: int = 65_536
    model_catalogue_refresh_seconds: int = 60
    model_catalogue_max_stale_seconds: int = 3600
    model_catalogue_cold_wait_seconds: int = 5


DEFAULTS = RequestLimits()
FIELDS: tuple[str, ...] = tuple(f.name for f in dataclasses.fields(RequestLimits))


def strictest(one: RequestLimits, other: RequestLimits) -> RequestLimits:
    """Field by field the lower number: every field is a ceiling, a deadline or a count."""
    return RequestLimits(
        **{name: min(getattr(one, name), getattr(other, name)) for name in FIELDS}
    )
