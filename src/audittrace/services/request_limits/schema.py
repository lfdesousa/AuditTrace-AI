"""The strict shape and the bounds of the request-limits policy document."""

from __future__ import annotations

from typing import Any

from audittrace.services.memory_write_limit import request_body_ceiling
from audittrace.services.request_limits.value import FIELDS, RequestLimits
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.schema import ConfigSchema

VERSION = 1
#: field -> (least, most). A bound that depends on another field is a rule below.
BOUNDS: dict[str, tuple[int, int]] = {
    # The most of a byte ceiling or a count is the largest value that was MEASURED
    # (ADDENDUM-6 section 9); a deadline changes how long a bounded number of places is held.
    "memory_max_body_bytes": (1, 68_157_440),
    "json_max_body_bytes": (1, 68_157_440),
    "console_files_max_body_bytes": (1, 68_157_440),
    "image_request_max_bytes": (1, 51_048_576),
    "body_idle_timeout_seconds": (1, 3600),
    "body_total_timeout_seconds": (1, 7200),
    "max_bodies_in_flight": (1, 64),
    "max_bodies_in_flight_per_user": (1, 64),
    "image_uploads_in_flight_per_user": (1, 4),
    "upstream_max_connections": (2, 100),
    "upstream_acquire_timeout_seconds": (1, 60),
    "console_discard_timeout_seconds": (1, 300),
    "console_discard_max_bytes": (1, 204_194_304),
    "image_file_max_bytes": (1, 25_000_000),
    "image_max_files": (1, 20),
    "image_max_parts": (1, 1_000),
    "image_request_places": (1, 4),
    "image_body_timeout_seconds": (1, 3600),
}


def _fail(reason: str) -> None:
    raise SchemaError(reason)


def _rules(v: RequestLimits) -> None:
    """What one field owes another, and what the BFF may not promise beyond the server."""
    if v.memory_max_body_bytes > request_body_ceiling("/memory/upload"):
        _fail(
            "memory_max_body_bytes is above what the memory server takes on /memory/upload"
        )
    if v.json_max_body_bytes > request_body_ceiling("/memory/episodic"):
        _fail(
            "json_max_body_bytes is above what the memory server takes for a JSON write"
        )
    if v.console_files_max_body_bytes > v.memory_max_body_bytes:
        _fail("console_files_max_body_bytes is above memory_max_body_bytes")
    if v.image_file_max_bytes > v.image_request_max_bytes:
        _fail("image_file_max_bytes is above image_request_max_bytes")
    if v.body_total_timeout_seconds <= v.image_body_timeout_seconds:
        _fail("body_total_timeout_seconds must be above image_body_timeout_seconds")
    if v.body_idle_timeout_seconds > v.body_total_timeout_seconds:
        _fail("body_idle_timeout_seconds is above body_total_timeout_seconds")
    if v.max_bodies_in_flight >= v.upstream_max_connections:
        _fail("max_bodies_in_flight must be below upstream_max_connections")
    if v.max_bodies_in_flight_per_user > v.max_bodies_in_flight:
        _fail("max_bodies_in_flight_per_user is above max_bodies_in_flight")
    if v.image_uploads_in_flight_per_user > v.image_request_places:
        _fail("image_uploads_in_flight_per_user is above image_request_places")
    if v.console_discard_max_bytes < v.image_request_max_bytes:
        _fail("console_discard_max_bytes is below image_request_max_bytes")
    if v.image_max_parts < v.image_max_files:
        _fail("image_max_parts is below image_max_files")


class RequestLimitsSchema(ConfigSchema[RequestLimits]):
    """``version`` and every field, no key more; each an integer inside its bounds."""

    def parse(self, document: Any) -> RequestLimits:
        if not isinstance(document, dict) or set(document) != {"version", *FIELDS}:
            _fail("the policy has exactly version and its fields")
        if document["version"] != VERSION or isinstance(document["version"], bool):
            _fail("version is 1")
        for name in FIELDS:
            value, (least, most) = document[name], BOUNDS[name]
            if not isinstance(value, int) or isinstance(value, bool):
                _fail(f"{name} is an integer")
            if not least <= value <= most:
                _fail(f"{name} is between {least} and {most}")
        limits = RequestLimits(**{name: document[name] for name in FIELDS})
        _rules(limits)
        return limits
