"""IR-1 ADDENDUM-3, the spec-gate conditions.

C1: a client that disconnects mid-body is not refused: no row, no count, no line.
S1: when the row of a refused body cannot be stored, nothing is counted or logged.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from audittrace import config
from audittrace.services.image_ingest import audit_row, metric
from tests import _image_ingest_rig_a3 as rig_a3
from tests._image_ingest_rig_a1 import leak_rig_a1
from tests._image_ingest_rig_a3 import (
    COUNTER,
    MULTIPART,
    SHAPES,
    Shape,
    drive,
    identity,
    points,
    refusal_lines,
    rows,
)


@pytest.fixture(autouse=True)
def _settings_reread() -> Iterator[None]:
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with leak_rig_a1(monkeypatch) as leak_rig:
        monkeypatch.setattr(
            metric,
            "_body_refused_total",
            leak_rig.meter.create_counter(COUNTER),
            raising=False,
        )
        yield leak_rig


class _AbortedBody(rig_a3.Body):
    """Sends its chunks, each announcing more, then the client goes away."""

    async def __call__(self) -> dict[str, Any]:
        self.reads += 1
        if self._left:
            chunk = self._left.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": True}
        return {"type": "http.disconnect"}


_HALF_A_PART = b'--a3-boundary\r\nContent-Disposition: form-data; name="files"'


class TestDisconnectMidBody:
    @pytest.mark.parametrize(
        "chunks", [(_HALF_A_PART,), ()], ids=["mid_body", "before_the_first_byte"]
    )
    def test_control_a_disconnect_leaves_no_row_no_count_and_no_line(
        self,
        client: Any,
        rig: Any,
        monkeypatch: pytest.MonkeyPatch,
        chunks: tuple[bytes, ...],
    ) -> None:
        """Breaks if an aborted upload is recorded as a broken body."""
        monkeypatch.setattr(rig_a3, "Body", _AbortedBody)
        shape = Shape(400, {}, content_type=MULTIPART, chunks=chunks)
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == 400, answer.body
        assert answer.reads == len(chunks) + 1, "the disconnect was not read"
        assert rows(client) == []
        assert points(rig) == []
        assert refusal_lines(rig) == []

    async def test_a_disconnect_after_the_whole_body_still_records(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if a disconnect that follows a complete body hides its refusal."""
        from audittrace import image_body_refusal  # noqa: PLC0415

        written: list[str] = []

        async def write_row(user_id: str, **kwargs: Any) -> bool:
            written.append(kwargs["failure_code"])
            return True

        monkeypatch.setattr(audit_row, "write_row", write_row)
        monkeypatch.setattr(metric, "count_body_refused", lambda **labels: None)
        messages = [
            {"type": "http.request", "body": b"x", "more_body": False},
            {"type": "http.disconnect"},
        ]

        async def receive() -> dict[str, Any]:
            return messages.pop(0)

        async def send(message: dict[str, Any]) -> None:
            pass

        state: dict[str, Any] = {}
        recorder = image_body_refusal.BodyRefusalRecorder(state, receive, send)
        state["image_caller"] = type("Caller", (), {"user_id": "u-1"})()
        await recorder.receive()
        await recorder.receive()
        await recorder.send({"type": "http.response.start", "status": 422})
        assert written == ["image_request_invalid"]


class TestRowNotStored:
    @pytest.mark.parametrize("shape", list(SHAPES.values()), ids=list(SHAPES))
    def test_an_unstored_row_counts_and_logs_nothing(
        self, client: Any, rig: Any, monkeypatch: pytest.MonkeyPatch, shape: Shape
    ) -> None:
        """Breaks if a refusal with no row is still counted or reported as refused."""

        async def not_stored(*args: Any, **kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(audit_row, "write_row", not_stored)
        with identity([]):
            answer = drive(client, monkeypatch, shape)
        assert answer.status == 503, answer.body
        assert points(rig) == []
        assert refusal_lines(rig) == []
