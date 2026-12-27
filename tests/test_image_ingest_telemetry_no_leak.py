"""IR-1 IMAGE-INGEST -- nothing of the file (name, bytes) reaches a log line, a span or a label.

B6 gate r1 lessons: the rig is instrumented (a real TracerProvider, the product's JSON
formatter) and every channel has a POSITIVE CONTROL that plants a leak and must see it:
``extra=`` fields, a direct ``span.set_attribute``, and the ``@log_call`` input capture.
No wall-clock assert anywhere.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from audittrace import telemetry
from audittrace.logging_config import log_call
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import (
    BYTES_MARKER,
    NAME_MARKER,
    PATH,
    UPLOAD_SCOPE,
    USER,
    leak_rig,
    png,
)

planted = logging.getLogger("tests.image_ingest.planted")


@log_call()
def _captures_its_input(filename: str) -> int:
    return len(filename)


class TestControls:
    def test_control_an_extra_field_is_seen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig:
            planted.info("image_ingest.accepted", extra={"file_name": NAME_MARKER})
        assert [hit for hit in rig.leaks(NAME_MARKER) if hit.startswith("log:")]

    def test_control_a_direct_span_attribute_is_seen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig, telemetry.start_span("image_ingest.sniff") as span:
            assert span is not None
            span.set_attribute("file.name", NAME_MARKER)  # type: ignore[attr-defined]
        assert [hit for hit in rig.leaks(NAME_MARKER) if hit.startswith("span:")]

    def test_control_a_log_call_input_capture_is_seen(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig:
            _captures_its_input(NAME_MARKER)
        assert rig.leaks(NAME_MARKER)

    def test_control_a_clean_line_is_not_a_leak(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig:
            planted.info("image_ingest.accepted", extra={"bytes": 12})
        assert rig.leaks(NAME_MARKER) == []


class TestIntakeLeaksNothing:
    def _upload(self, client: Any) -> Any:
        data = png(text=BYTES_MARKER)
        with identity(USER, UPLOAD_SCOPE):
            return client.post(PATH, files=[("files", (NAME_MARKER, data, "image/png"))], headers=bearer(USER))

    def test_no_file_name_and_no_content_ships(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig:
            answer = self._upload(client)
        assert answer.status_code == 202, answer.text
        assert rig.leaks(NAME_MARKER) == []
        assert rig.leaks(BYTES_MARKER.decode()) == []

    def test_the_intake_stage_has_its_span(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig:
            answer = self._upload(client)
        assert answer.status_code == 202, answer.text
        assert "image_ingest.intake" in rig.span_names()

    def test_every_line_of_the_stage_carries_the_three_ids(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        with leak_rig(monkeypatch) as rig:
            answer = self._upload(client)
        assert answer.status_code == 202, answer.text
        lines = [line for line in rig.handler.lines if "image_ingest." in line]
        assert lines
        for line in lines:
            assert '"user_id"' in line and '"trace_id"' in line and '"image_id"' in line
