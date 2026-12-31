"""The strict shape and the bounds of the request-limits policy document.

A refusal is a closed :class:`Reason` code, with a field name where the rule is about one
field. The sentence an administrator reads is built by :func:`reason_sentence` from the
constants of this module, never from the text of the exception, so no exception text can
reach an HTTP answer (CodeQL py/stack-trace-exposure).
"""

from __future__ import annotations

import enum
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
    # The stale limit is not raised above the ruled 3600 s: the policy itself is read from
    # the same store, and an unreadable policy never lifts a number.
    "model_catalogue_max_bytes": (1, 65_536),
    "model_catalogue_refresh_seconds": (1, 3600),
    "model_catalogue_max_stale_seconds": (1, 3600),
    "model_catalogue_cold_wait_seconds": (1, 60),
}


class Reason(enum.Enum):
    """Every way the request-limits document is refused."""

    KEYS = enum.auto()
    VERSION = enum.auto()
    NOT_AN_INTEGER = enum.auto()
    OUT_OF_BOUNDS = enum.auto()
    MEMORY_ABOVE_SERVER = enum.auto()
    JSON_ABOVE_SERVER = enum.auto()
    CONSOLE_FILES_ABOVE_MEMORY = enum.auto()
    IMAGE_FILE_ABOVE_REQUEST = enum.auto()
    TOTAL_NOT_ABOVE_IMAGE_TIMEOUT = enum.auto()
    IDLE_ABOVE_TOTAL = enum.auto()
    BODIES_NOT_BELOW_UPSTREAM = enum.auto()
    BODIES_PER_USER_ABOVE_ALL = enum.auto()
    IMAGE_PER_USER_ABOVE_PLACES = enum.auto()
    DISCARD_BELOW_REQUEST = enum.auto()
    PARTS_BELOW_FILES = enum.auto()
    CATALOGUE_STALE_BELOW_THREE_REFRESHES = enum.auto()


#: The reasons about ONE field: their sentence is a template over ``name``/``least``/``most``.
_FIELD_SENTENCES: dict[Reason, str] = {
    Reason.NOT_AN_INTEGER: "{name} is an integer",
    Reason.OUT_OF_BOUNDS: "{name} is between {least} and {most}",
}
#: The reasons whose sentence is fixed.
_SENTENCES: dict[Reason, str] = {
    Reason.KEYS: "the policy has exactly version and its fields",
    Reason.VERSION: "version is 1",
    Reason.MEMORY_ABOVE_SERVER: (
        "memory_max_body_bytes is above what the memory server takes on /memory/upload"
    ),
    Reason.JSON_ABOVE_SERVER: (
        "json_max_body_bytes is above what the memory server takes for a JSON write"
    ),
    Reason.CONSOLE_FILES_ABOVE_MEMORY: (
        "console_files_max_body_bytes is above memory_max_body_bytes"
    ),
    Reason.IMAGE_FILE_ABOVE_REQUEST: (
        "image_file_max_bytes is above image_request_max_bytes"
    ),
    Reason.TOTAL_NOT_ABOVE_IMAGE_TIMEOUT: (
        "body_total_timeout_seconds must be above image_body_timeout_seconds"
    ),
    Reason.IDLE_ABOVE_TOTAL: (
        "body_idle_timeout_seconds is above body_total_timeout_seconds"
    ),
    Reason.BODIES_NOT_BELOW_UPSTREAM: (
        "max_bodies_in_flight must be below upstream_max_connections"
    ),
    Reason.BODIES_PER_USER_ABOVE_ALL: (
        "max_bodies_in_flight_per_user is above max_bodies_in_flight"
    ),
    Reason.IMAGE_PER_USER_ABOVE_PLACES: (
        "image_uploads_in_flight_per_user is above image_request_places"
    ),
    Reason.DISCARD_BELOW_REQUEST: (
        "console_discard_max_bytes is below image_request_max_bytes"
    ),
    Reason.PARTS_BELOW_FILES: "image_max_parts is below image_max_files",
    Reason.CATALOGUE_STALE_BELOW_THREE_REFRESHES: (
        "model_catalogue_max_stale_seconds is below three times "
        "model_catalogue_refresh_seconds"
    ),
}


def reason_sentence(code: Reason, field: str | None = None) -> str | None:
    """The sentence of ``code``, or ``None`` for a code or a field outside the closed sets.

    The field name put into a sentence is the member of :data:`FIELDS` that ``field``
    equals, never ``field`` itself; the bounds come from :data:`BOUNDS`.
    """
    template = _FIELD_SENTENCES.get(code)
    if template is None:
        return _SENTENCES.get(code)
    name = next((known for known in FIELDS if known == field), None)
    if name is None:
        return None
    least, most = BOUNDS[name]
    return template.format(name=name, least=least, most=most)


class RequestLimitsSchemaError(SchemaError):
    """A refused request-limits document: ``code`` and, for a field rule, ``field``."""

    def __init__(self, code: Reason, field: str | None = None) -> None:
        super().__init__(reason_sentence(code, field) or "the document is not valid")
        self.code = code
        self.field = field


def _fail(code: Reason, field: str | None = None) -> None:
    raise RequestLimitsSchemaError(code, field)


def _rules(v: RequestLimits) -> None:
    """What one field owes another, and what the BFF may not promise beyond the server."""
    if v.memory_max_body_bytes > request_body_ceiling("/memory/upload"):
        _fail(Reason.MEMORY_ABOVE_SERVER)
    if v.json_max_body_bytes > request_body_ceiling("/memory/episodic"):
        _fail(Reason.JSON_ABOVE_SERVER)
    if v.console_files_max_body_bytes > v.memory_max_body_bytes:
        _fail(Reason.CONSOLE_FILES_ABOVE_MEMORY)
    if v.image_file_max_bytes > v.image_request_max_bytes:
        _fail(Reason.IMAGE_FILE_ABOVE_REQUEST)
    if v.body_total_timeout_seconds <= v.image_body_timeout_seconds:
        _fail(Reason.TOTAL_NOT_ABOVE_IMAGE_TIMEOUT)
    if v.body_idle_timeout_seconds > v.body_total_timeout_seconds:
        _fail(Reason.IDLE_ABOVE_TOTAL)
    if v.max_bodies_in_flight >= v.upstream_max_connections:
        _fail(Reason.BODIES_NOT_BELOW_UPSTREAM)
    if v.max_bodies_in_flight_per_user > v.max_bodies_in_flight:
        _fail(Reason.BODIES_PER_USER_ABOVE_ALL)
    if v.image_uploads_in_flight_per_user > v.image_request_places:
        _fail(Reason.IMAGE_PER_USER_ABOVE_PLACES)
    if v.console_discard_max_bytes < v.image_request_max_bytes:
        _fail(Reason.DISCARD_BELOW_REQUEST)
    if v.image_max_parts < v.image_max_files:
        _fail(Reason.PARTS_BELOW_FILES)
    # One failed catalogue check must never be enough to stop chat. A check ends within
    # half a refresh: good check, sleep, failed check, sleep, next check is three at most.
    if v.model_catalogue_max_stale_seconds < 3 * v.model_catalogue_refresh_seconds:
        _fail(Reason.CATALOGUE_STALE_BELOW_THREE_REFRESHES)


class RequestLimitsSchema(ConfigSchema[RequestLimits]):
    """``version`` and every field, no key more; each an integer inside its bounds."""

    def parse(self, document: Any) -> RequestLimits:
        if not isinstance(document, dict) or set(document) != {"version", *FIELDS}:
            _fail(Reason.KEYS)
        if document["version"] != VERSION or isinstance(document["version"], bool):
            _fail(Reason.VERSION)
        for name in FIELDS:
            value, (least, most) = document[name], BOUNDS[name]
            if not isinstance(value, int) or isinstance(value, bool):
                _fail(Reason.NOT_AN_INTEGER, name)
            if not least <= value <= most:
                _fail(Reason.OUT_OF_BOUNDS, name)
        limits = RequestLimits(**{name: document[name] for name in FIELDS})
        _rules(limits)
        return limits
