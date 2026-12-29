"""IR-1 ADDENDUM-3 -- a refused request body leaves its audit row, its count and its log
line, and the token is checked before the body is read.

Operator ruling 2026-12-28 20:49. Every request goes through the whole application at the
ASGI boundary (``tests/_image_ingest_rig_a3.py``); rows are read from the store, never from
a spy on the writer. No wall-clock assert anywhere. Each test says what breaks it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest

from audittrace import config
from audittrace.services.image_ingest import (
    audit_row,
    failure_classes,
    metric,
    metric_labels,
)
from audittrace.services.image_ingest.refusal_codes import ITEM_CODES, REQUEST_CODES
from tests._image_ingest_rig import BYTES_MARKER, NAME_MARKER, SVG, USER
from tests._image_ingest_rig_a1 import leak_rig_a1
from tests._image_ingest_rig_a3 import (
    BODY_REFUSALS,
    COUNTER,
    GOOD,
    SHAPES,
    TEXT_MARKER,
    TOKEN,
    Shape,
    drive,
    identity,
    part,
    points,
    refusal_lines,
    rows,
)

TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
MARKERS = (NAME_MARKER, BYTES_MARKER.decode(), TEXT_MARKER, TOKEN)
EVERY_SHAPE = pytest.mark.parametrize("shape", list(SHAPES.values()), ids=list(SHAPES))
NO_VALID_TOKEN = pytest.mark.parametrize(
    ("token", "verifies", "detail"),
    [
        (None, True, "Missing authentication token"),
        (TOKEN, False, "Invalid or expired token"),
    ],
    ids=["no_token", "token_does_not_verify"],
)


@pytest.fixture(autouse=True)
def _settings_reread() -> Iterator[None]:
    """The environment edits of a test never outlive it in the settings cache."""
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Logs, spans and a meter that are read back; the request runs under one trace."""
    with leak_rig_a1(monkeypatch) as leak_rig:
        yield leak_rig


def _counted(rig: Any, monkeypatch: pytest.MonkeyPatch, *, must_exist: bool) -> None:
    """Route the body-refusal counter into the rig's meter."""
    monkeypatch.setattr(
        metric,
        "_body_refused_total",
        rig.meter.create_counter(COUNTER),
        raising=must_exist,
    )


def _matches(answer: Any, shape: Shape) -> bool:
    """The answer of today: our own bodies whole, the framework's by its stable keys."""
    body = answer.json()
    if "type" in shape.answer:
        (item,) = body["detail"]
        return {key: item[key] for key in shape.answer} == shape.answer
    return bool(body == shape.answer)


class TestRefusedBodyAnswers:
    @EVERY_SHAPE
    def test_control_the_refusal_keeps_its_status_and_body(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape
    ) -> None:
        """Green today and after: breaks if the change alters what the caller is answered."""
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == shape.status, answer.body
        assert _matches(answer, shape), answer.body
        if shape.reads_nothing:
            assert answer.reads == 0


class TestRefusedBodyIsAudited:
    @EVERY_SHAPE
    def test_a_refused_body_writes_exactly_one_failed_row(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape
    ) -> None:
        """Breaks if the refusal writes no row, two rows, or a row for another user, class or trace."""
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == shape.status, answer.body
        stored = rows(client)
        assert len(stored) == 1, f"{len(stored)} rows for a {shape.status}"
        row = stored[0]
        assert (row.event_class, row.source, row.status, row.failure_class, row.user_id, row.session_id) == (
            "image_ingest", "image_ingest", "failed", shape.failure, USER, None)  # fmt: skip
        assert row.question == f"image intake refused {shape.failure}"
        assert answer.trace_id is not None and TRACE_ID.match(answer.trace_id)
        assert row.trace_id == answer.trace_id

    @EVERY_SHAPE
    def test_a_refused_body_counts_once_with_its_status_and_reason(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape
    ) -> None:
        """Breaks if the counter is missing, counts twice, or carries any other label."""
        _counted(rig, monkeypatch, must_exist=True)
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == shape.status, answer.body
        assert points(rig) == [
            (COUNTER, {"status": str(shape.status), "reason": shape.failure}, 1)
        ]

    @EVERY_SHAPE
    def test_a_refused_body_logs_one_line_with_the_ids_and_no_content(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape
    ) -> None:
        """Breaks if the line is missing or doubled, lacks the trace id, or anything of the
        body, a file name or the token reaches a log line, a span or a label."""
        _counted(rig, monkeypatch, must_exist=False)
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == shape.status, answer.body
        lines = refusal_lines(rig)
        assert len(lines) == 1, f"{len(lines)} refusal lines"
        line = lines[0]
        assert (line["level"], line["user_id"], line["trace_id"], line["image_id"], line["status"], line["code"]) == (
            "WARNING", USER, answer.trace_id, None, shape.status, shape.failure)  # fmt: skip
        assert set(line) <= {
            "timestamp",
            "level",
            "logger",
            "message",
            "trace_id",
            "span_id",
            "user_id",
            "session_id",
            "image_id",
            "status",
            "code",
        }
        own = [text for text in rig.handler.lines if '"audittrace.' in text]
        for marker in MARKERS:
            assert [text for text in own if marker in text] == [], marker
            assert [
                hit for hit in rig.leaks(marker) if not hit.startswith("log:")
            ] == [], marker

    @EVERY_SHAPE
    def test_a_refusal_whose_row_cannot_be_stored_is_503(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape
    ) -> None:
        """Breaks if a refused body is answered without its row."""

        async def not_stored(*args: Any, **kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(audit_row, "write_row", not_stored)
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == 503, answer.body
        assert answer.json()["code"] == "image_pipeline_unavailable"
        assert rows(client) == []


class TestNoValidTokenNoRow:
    @EVERY_SHAPE
    @NO_VALID_TOKEN
    def test_without_a_valid_token_the_answer_is_401_and_nothing_is_read_or_written(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape, token: str | None, verifies: bool, detail: str,
    ) -> None:  # fmt: skip
        """Breaks if a caller with no valid token gets a body read, a row, a count or a
        refusal line: an unauthenticated caller must not be able to fill the audit table."""
        _counted(rig, monkeypatch, must_exist=False)
        with identity([], verifies=verifies):
            answer = drive(client, monkeypatch, shape, token=token)
        assert answer.status == 401, answer.body
        assert answer.json() == {"detail": detail}
        assert answer.reads == 0, f"{answer.reads} body reads before the 401"
        assert rows(client) == []
        assert points(rig) == []
        assert refusal_lines(rig) == []


class TestTokenBeforeBody:
    def test_the_token_is_checked_before_the_first_body_read(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if any body byte is asked for before the signature check (an order of
        recorded events, not a clock)."""
        events: list[str] = []
        with identity(events):
            answer = drive(client, monkeypatch, GOOD, events)
        assert answer.status == 202, answer.body
        assert "token" in events and "read" in events
        assert events.index("token") < events.index("read"), events

    def test_control_an_accepted_upload_is_unchanged(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Green today and after: one item, one success row, no refusal count, no refusal line."""
        _counted(rig, monkeypatch, must_exist=False)
        with identity([]):
            answer = drive(client, monkeypatch, GOOD)
        assert answer.status == 202, answer.body
        assert [item["status"] for item in answer.json()["items"]] == ["pending_scan"]
        assert [(row.status, row.failure_class) for row in rows(client)] == [
            ("success", None)
        ]
        assert points(rig) == [] and refusal_lines(rig) == []


class TestHandlerRefusalsAreNotBodyRefusals:
    def test_control_a_bad_tier_still_writes_its_one_row_and_no_count(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Green today and after: breaks if a refusal the handler already records gets a
        second row, a body-refusal class or a body-refusal count."""
        _counted(rig, monkeypatch, must_exist=False)
        with identity([]):
            answer = drive(client, monkeypatch, GOOD, query="tier=public")
        assert answer.status == 400, answer.body
        assert [row.failure_class for row in rows(client)] == ["image_bad_tier"]
        assert points(rig) == [] and refusal_lines(rig) == []

    def test_control_a_422_with_items_keeps_its_per_file_row_only(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Green today and after: every file refused is 422 with items, not a refused body."""
        _counted(rig, monkeypatch, must_exist=False)
        data = part("files", SVG)
        with identity([]):
            answer = drive(
                client, monkeypatch, Shape(422, {}, chunks=(data,), declared=len(data))
            )
        assert answer.status == 422, answer.body
        assert [item["code"] for item in answer.json()["items"]] == [
            "image_svg_not_supported"
        ]
        assert [row.failure_class for row in rows(client)] == [
            "image_svg_not_supported"
        ]
        assert points(rig) == [] and refusal_lines(rig) == []


class TestClosedVocabulary:
    def test_the_audit_classes_grow_by_exactly_three(self) -> None:
        """Breaks if a class is added, renamed or dropped, or is wider than the column."""
        earlier = {
            "image_malware_rejected",
            "image_scan_failed",
            "image_rendition_mismatch",
            "image_bad_tier",
            "image_scope_missing",
        }
        added = {
            "image_request_body_timeout",
            "image_request_invalid",
            "image_request_malformed",
        }
        assert (
            failure_classes.FAILURE_CLASSES
            == ITEM_CODES | REQUEST_CODES | earlier | added
        )
        assert added.isdisjoint(REQUEST_CODES), "the answer vocabulary does not change"
        assert max(map(len, failure_classes.FAILURE_CLASSES)) <= 32

    def test_the_refusal_map_is_closed_and_every_reason_is_an_audit_class(self) -> None:
        """Breaks if a status or reason is added without this pin."""
        assert metric_labels.BODY_REFUSALS == BODY_REFUSALS
        assert set(BODY_REFUSALS.values()) <= failure_classes.FAILURE_CLASSES

    @pytest.mark.parametrize(
        ("status", "reason"),
        [
            (413, "image_request_invalid"),
            (418, "image_request_too_large"),
            (413, "a.png"),
        ],
    )
    def test_the_counter_refuses_a_pair_outside_the_map(
        self, status: int, reason: str
    ) -> None:
        """Breaks if a label value outside the closed map can be recorded."""
        with pytest.raises(ValueError, match="body refusal"):
            metric.count_body_refused(status=status, reason=reason)
