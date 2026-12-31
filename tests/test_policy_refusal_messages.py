"""The answers of the three admin policy PUTs carry no exception text (CodeQL
py/stack-trace-exposure), and the reason the administrator reads is unchanged.

The sentences below are the ones the schema gave before the reason codes existed: they are
typed HERE as the contract, so the product's table cannot drift without a red test.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import pytest

from audittrace.routes import (
    image_ingest_policy,
    request_limits_policy,
    web_search_policy,
)
from audittrace.services.image_ingest.policy_schema import ImageIngestPolicySchema
from audittrace.services.request_limits import schema as limits_schema
from audittrace.services.request_limits.schema import (
    BOUNDS,
    Reason,
    RequestLimitsSchema,
    RequestLimitsSchemaError,
    reason_sentence,
)
from audittrace.services.request_limits.value import FIELDS
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.web_search.policy_schema import ReadPolicySchema
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import USER
from tests.test_request_limits_policy import DOCUMENT, RULED

URL = "/system/request-limits/policy"
PREFIX = "The request-limits policy document is not valid"
CODE = "request_limits_policy_invalid"

# --- the sentences of the schema, one per rule, and a document that breaks exactly that rule ---

KEYS = "the policy has exactly version and its fields"
CROSS: dict[str, tuple[dict[str, int], str]] = {
    "json_above_the_server": (
        {"json_max_body_bytes": 26_214_401},
        "json_max_body_bytes is above what the memory server takes for a JSON write",
    ),
    "console_above_memory": (
        {"memory_max_body_bytes": 1000, "console_files_max_body_bytes": 1001},
        "console_files_max_body_bytes is above memory_max_body_bytes",
    ),
    "file_above_request": (
        {
            "image_request_max_bytes": 1000,
            "image_file_max_bytes": 1001,
            "console_discard_max_bytes": 1000,
        },
        "image_file_max_bytes is above image_request_max_bytes",
    ),
    "total_not_above_image": (
        {"body_total_timeout_seconds": 300},
        "body_total_timeout_seconds must be above image_body_timeout_seconds",
    ),
    "idle_above_total": (
        {"body_idle_timeout_seconds": 331},
        "body_idle_timeout_seconds is above body_total_timeout_seconds",
    ),
    "bodies_at_upstream": (
        {
            "max_bodies_in_flight": 10,
            "max_bodies_in_flight_per_user": 8,
            "upstream_max_connections": 10,
        },
        "max_bodies_in_flight must be below upstream_max_connections",
    ),
    "per_user_above_all": (
        {"max_bodies_in_flight": 10, "max_bodies_in_flight_per_user": 11},
        "max_bodies_in_flight_per_user is above max_bodies_in_flight",
    ),
    "image_per_user_above_places": (
        {"image_request_places": 1, "image_uploads_in_flight_per_user": 2},
        "image_uploads_in_flight_per_user is above image_request_places",
    ),
    "discard_below_request": (
        {"console_discard_max_bytes": 51_048_575},
        "console_discard_max_bytes is below image_request_max_bytes",
    ),
    "parts_below_files": (
        {"image_max_parts": 19},
        "image_max_parts is below image_max_files",
    ),
    "catalogue_stale_below_three_refreshes": (
        {
            "model_catalogue_refresh_seconds": 101,
            "model_catalogue_max_stale_seconds": 302,
        },
        "model_catalogue_max_stale_seconds is below three times "
        "model_catalogue_refresh_seconds",
    ),
}


def _cases() -> dict[str, tuple[Any, str]]:
    """Every rule of the schema: structure, version, every field's type and both bounds,
    every cross-field rule. Generated from ``FIELDS`` and ``BOUNDS``."""
    cases: dict[str, tuple[Any, str]] = {
        "not_an_object": ([1], KEYS),
        "unknown_key": ({**DOCUMENT, "extra": 1}, KEYS),
        "no_version": ({k: v for k, v in DOCUMENT.items() if k != "version"}, KEYS),
        "version_2": ({**DOCUMENT, "version": 2}, "version is 1"),
        "version_true": ({**DOCUMENT, "version": True}, "version is 1"),
    }
    for name in FIELDS:
        least, most = BOUNDS[name]
        between = f"{name} is between {least} and {most}"
        cases[f"missing_{name}"] = (
            {k: v for k, v in DOCUMENT.items() if k != name},
            KEYS,
        )
        for kind, value in (
            ("text", "1"),
            ("bool", True),
            ("float", 1.5),
            ("null", None),
        ):
            cases[f"{kind}_{name}"] = (
                {**DOCUMENT, name: value},
                f"{name} is an integer",
            )
        cases[f"below_{name}"] = ({**DOCUMENT, name: least - 1}, between)
        cases[f"above_{name}"] = ({**DOCUMENT, name: most + 1}, between)
    for rule, (over, sentence) in CROSS.items():
        cases[rule] = ({**DOCUMENT, **over}, sentence)
    return cases


CASES = _cases()


class Rows:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def persist(self, *args: Any, **kwargs: Any) -> int:
        self.seen.append({**kwargs, "_args": args})
        return 1


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> Rows:
    held = Rows()
    for route in (request_limits_policy, image_ingest_policy, web_search_policy):
        monkeypatch.setattr(route, "_persist_interaction", held.persist)
        monkeypatch.setattr(
            route.store,
            "write_object",
            lambda key, data: pytest.fail("an invalid policy was stored"),
        )
    return held


def _put(client: Any, url: str, document: Any) -> Any:
    with identity(USER, "audittrace:admin"):
        return client.put(url, json=document, headers=bearer(USER))


def _bytes(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def _refusal(reason: str | None) -> bytes:
    tail = "." if reason is None else f": {reason}."
    return _bytes({"code": CODE, "message": PREFIX + tail})


def _one_failed_row(rows: Rows, failure_class: str) -> None:
    assert len(rows.seen) == 1
    row = rows.seen[0]
    assert (
        row["status"],
        row["failure_class"],
        row["event_class"],
        row["web_search"],
    ) == ("failed", failure_class, "policy_change", None)


def test_every_schema_reason_is_answered_byte_identically(
    client: Any, rows: Rows
) -> None:
    """The whole set in one comparison: status and body bytes of every rule's case."""
    got: dict[str, tuple[int, bytes]] = {}
    for name, (document, _) in CASES.items():
        answer = _put(client, URL, document)
        got[name] = (answer.status_code, answer.content)
    assert got == {
        name: (400, _refusal(sentence)) for name, (_, sentence) in CASES.items()
    }
    assert [
        (r["status"], r["failure_class"], r["event_class"], r["web_search"])
        for r in rows.seen
    ] == [("failed", CODE, "policy_change", None)] * len(CASES)


def test_the_memory_ceiling_reason_where_the_server_takes_less(
    client: Any, rows: Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule is reachable only where the server's ceiling is below the field's range."""
    monkeypatch.setattr(
        limits_schema,
        "request_body_ceiling",
        lambda path: 10 if path == "/memory/upload" else 10**12,
    )
    answer = _put(client, URL, DOCUMENT)
    assert (answer.status_code, answer.content) == (
        400,
        _refusal(
            "memory_max_body_bytes is above what the memory server takes on /memory/upload"
        ),
    )


def test_the_cases_reach_every_reason_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reason added without a case (or never raised) is red."""
    seen: set[Reason] = set()
    documents = [document for document, _ in CASES.values()]

    def parse(document: Any) -> None:
        try:
            RequestLimitsSchema().parse(document)
        except RequestLimitsSchemaError as exc:
            seen.add(exc.code)

    for document in documents:
        parse(document)
    monkeypatch.setattr(limits_schema, "request_body_ceiling", lambda path: 10)
    parse(DOCUMENT)
    assert seen == set(Reason)


def test_a_body_that_is_not_json_keeps_its_answer(client: Any, rows: Rows) -> None:
    with identity(USER, "audittrace:admin"):
        answer = client.put(URL, content=b"{nope", headers=bearer(USER))
    assert (answer.status_code, answer.content) == (
        400,
        _refusal("the body is not JSON"),
    )
    _one_failed_row(rows, CODE)


# --- no exception text reaches an answer or a row ----------------------------------------------


def _sentinel() -> str:
    return f"SENTINEL-{uuid.uuid4().hex}"


def _raising(error: BaseException) -> Any:
    def parse(self: Any, document: Any) -> Any:
        raise error

    return parse


def _with_args(error: SchemaError, text: str) -> SchemaError:
    error.args = (text,)
    return error


ROUTES: dict[str, tuple[str, type, dict[str, Any], str, bytes]] = {
    "request_limits": (
        URL,
        RequestLimitsSchema,
        DOCUMENT,
        CODE,
        _refusal(None),
    ),
    "image_ingest": (
        "/system/image-ingest/policy",
        ImageIngestPolicySchema,
        {"version": 1},
        "image_ingest_policy_invalid",
        _bytes(
            {
                "code": "image_ingest_policy_invalid",
                "message": "The image-ingest policy document is not valid.",
            }
        ),
    ),
    "web_search": (
        "/system/web-search/read-policy",
        ReadPolicySchema,
        {"schema": 1},
        "web_search_policy_invalid",
        b"",  # the OpenAI error body: pinned by its message below
    ),
}


def _no_leak(answer: Any, rows: Rows, sentinel: str) -> None:
    assert sentinel not in answer.text
    assert "Traceback" not in answer.text
    assert sentinel not in str(answer.headers)
    assert sentinel not in repr(rows.seen)


@pytest.mark.parametrize("name", list(ROUTES))
def test_the_message_of_a_schema_error_never_reaches_the_answer(
    client: Any, rows: Rows, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    url, schema, document, failure_class, expected = ROUTES[name]
    sentinel = _sentinel()
    monkeypatch.setattr(schema, "parse", _raising(SchemaError(sentinel)))
    answer = _put(client, url, document)
    assert answer.status_code == 400
    _no_leak(answer, rows, sentinel)
    if expected:
        assert answer.content == expected
    else:
        assert answer.json()["error"]["message"] == (
            "The read policy document is not valid."
        )
    _one_failed_row(rows, failure_class)


@pytest.mark.parametrize("name", list(ROUTES))
def test_the_message_of_a_value_error_never_reaches_the_answer(
    client: Any, rows: Rows, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The body that cannot be read: the decoder's own words stay out of the answer."""
    url, _, document, failure_class, _ = ROUTES[name]
    sentinel = _sentinel()

    async def unreadable(self: Any) -> Any:
        raise ValueError(sentinel)

    monkeypatch.setattr("starlette.requests.Request.json", unreadable)
    answer = _put(client, url, document)
    assert answer.status_code == 400
    _no_leak(answer, rows, sentinel)
    _one_failed_row(rows, failure_class)


def test_a_reasoned_error_is_answered_from_its_code_not_from_its_message(
    client: Any, rows: Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = _sentinel()
    error = _with_args(RequestLimitsSchemaError(Reason.VERSION), sentinel)
    monkeypatch.setattr(RequestLimitsSchema, "parse", _raising(error))
    answer = _put(client, URL, DOCUMENT)
    assert (answer.status_code, answer.content) == (400, _refusal("version is 1"))
    _no_leak(answer, rows, sentinel)


@pytest.mark.parametrize("code", [Reason.NOT_AN_INTEGER, Reason.OUT_OF_BOUNDS])
@pytest.mark.parametrize("field", [None, "version", "SENTINEL"])
def test_a_field_outside_the_closed_set_is_never_in_a_message(
    client: Any,
    rows: Rows,
    monkeypatch: pytest.MonkeyPatch,
    code: Reason,
    field: str | None,
) -> None:
    name = _sentinel() if field == "SENTINEL" else field
    error = RequestLimitsSchemaError(code, name)
    assert reason_sentence(code, name) is None
    assert name is None or name not in str(error)
    monkeypatch.setattr(RequestLimitsSchema, "parse", _raising(error))
    answer = _put(client, URL, DOCUMENT)
    assert (answer.status_code, answer.content) == (400, _refusal(None))


def test_a_code_outside_the_closed_set_is_answered_without_a_reason(
    client: Any, rows: Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = _sentinel()
    error = RequestLimitsSchemaError(Reason.VERSION)
    error.code = sentinel  # type: ignore[assignment]
    monkeypatch.setattr(RequestLimitsSchema, "parse", _raising(error))
    answer = _put(client, URL, DOCUMENT)
    assert (answer.status_code, answer.content) == (400, _refusal(None))
    _no_leak(answer, rows, sentinel)


def test_the_refusal_is_logged_with_the_exception(
    client: Any, rows: Rows, caplog: pytest.LogCaptureFixture
) -> None:
    """The detail belongs in the log (Loki), and only there."""
    with caplog.at_level(logging.WARNING, logger=request_limits_policy.__name__):
        answer = _put(client, URL, {**DOCUMENT, "version": 2})
    records = [
        r
        for r in caplog.records
        if r.name == request_limits_policy.__name__
        and r.getMessage() == "request limits policy document refused"
    ]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], RequestLimitsSchemaError)
    assert str(record.exc_info[1]) == "version is 1"
    assert "Traceback" not in answer.text


def test_the_ruled_document_is_still_accepted() -> None:
    """Control: the codes did not change what is valid."""
    assert (
        RequestLimitsSchema().parse(DOCUMENT).image_max_files
        == RULED["image_max_files"]
    )
