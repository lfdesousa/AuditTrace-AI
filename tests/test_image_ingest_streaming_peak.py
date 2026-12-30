"""IR-1 step 4 -- gate S7 on the built route: what ONE image request holds while it is read.

The body is generated piece by piece (one reused block) and never exists whole; the store
keeps nothing of what it is sent. Logging is off while the peak is traced: the records the
test harness KEEPS (caplog) are not memory the server holds. The bound is traced allocation, not time. The shapes are
the ADDENDUM-6 ones and the three refused-file shapes of gate condition S1.
"""

from __future__ import annotations

import contextlib
import logging
import tracemalloc
from collections.abc import Iterator
from typing import Any

import pytest
from audittrace_object_storage import StagedObject

from audittrace import config, dependencies
from tests import _image_ingest_rig_a3 as rig_a3
from tests._image_ingest_rig_a3 import Shape, drive, identity
from tests._image_store_families import DictProvider
from tests._image_stream_rig import CLOSING, file_part, policy_of

MIB = 1024 * 1024
PIECE = 65_536
BLOCK = b"\x07" * PIECE
PNG = b"\x89PNG\r\n\x1a\n"
#: The measured bound of ADDENDUM-6 section 5 (10.3 MiB) with room for the application.
BOUND = 12 * MIB


class Dropping(StagedObject):
    """A staged write whose store keeps nothing."""

    def _send_part(self, number: int, data: bytes) -> str:
        return f"etag-{number}"

    def _complete(self, parts: list[tuple[int, str]]) -> None: ...

    def _abort(self) -> None: ...


class DroppingProvider(DictProvider):
    def __init__(self) -> None:
        super().__init__()
        self.sizes: list[int] = []
        self.staged: list[Dropping] = []

    def staged_put(
        self, bucket: str, key: str, content_type: str | None = None
    ) -> StagedObject:
        staged = Dropping(bucket, key)
        self.staged.append(staged)
        return staged


class Generated(rig_a3.Body):
    """A scripted body made while it is read."""

    sizes: list[int] = []

    def __init__(self, shape: Shape, events: list[str]) -> None:
        super().__init__(shape, events)
        self._pieces = self._make()

    def _make(self) -> Iterator[bytes]:
        for size in self.sizes:
            yield file_part(PNG)[:-2]
            left = size - len(PNG)
            while left > 0:
                yield BLOCK if left >= PIECE else BLOCK[:left]
                left -= PIECE
            yield b"\r\n"
        yield CLOSING

    async def __call__(self) -> dict[str, Any]:
        self.reads += 1
        piece = next(self._pieces, None)
        if piece is None:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": piece, "more_body": True}


SHAPES: dict[str, tuple[list[int], int, list[str | None]]] = {
    "20x2550000": ([2_550_000] * 20, 25_000_000, [None] * 20),
    "10x5000000": ([5_000_000] * 10, 25_000_000, [None] * 10),
    "2x25000000": ([25_000_000] * 2, 25_000_000, [None] * 2),
    "refused_2x25300000": ([25_300_000] * 2, 25_000_000, ["image_too_large"] * 2),
    "refused_12x4200000": ([4_200_000] * 12, 4_100_000, ["image_too_large"] * 12),
    "refused_20x2550000": ([2_550_000] * 20, 2_480_000, ["image_too_large"] * 20),
}


@pytest.fixture(autouse=True)
def _settings_reread() -> Iterator[None]:
    yield
    config.get_settings.cache_clear()


@pytest.mark.parametrize("label", list(SHAPES))
def test_one_request_holds_at_most_two_parts(
    client: Any, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    """Breaks if a file is held whole, if a sealed or refused file keeps its part."""
    sizes, ceiling, expected = SHAPES[label]
    provider = DroppingProvider()
    monkeypatch.setattr(
        dependencies, "_create_object_storage_provider", lambda settings: provider
    )
    policy_of(monkeypatch, image_file_max_bytes=ceiling)
    monkeypatch.setattr(Generated, "sizes", sizes)
    monkeypatch.setattr(rig_a3, "Body", Generated)
    with identity([]):
        drive(client, monkeypatch, Shape(0, {}, chunks=()))  # warm the imports
        tracemalloc.start()
        with contextlib.ExitStack() as tracing:
            tracing.callback(tracemalloc.stop)
            logging.disable(logging.CRITICAL)
            tracing.callback(logging.disable, logging.NOTSET)
            answer = drive(client, monkeypatch, Shape(0, {}, chunks=()))
            peak = tracemalloc.get_traced_memory()[1]
    codes = [item["code"] for item in answer.json()["items"]]
    assert codes == expected, answer.body
    print(f"S7 {label}: body {sum(sizes)} bytes, peak {peak / MIB:.1f} MiB")
    assert peak < BOUND, f"{label}: {peak / MIB:.1f} MiB"
