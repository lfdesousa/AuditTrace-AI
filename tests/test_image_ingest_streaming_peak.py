"""IR-1 step 4 -- gate S7 on the built route: what ONE image request holds while it is read.

The body is generated piece by piece (one reused block) and never exists whole; the store
keeps nothing of what it is sent. Logging is off while the peak is traced: the records the
test harness KEEPS (caplog) are not memory the server holds. The bound is traced allocation, not time. The shapes are
the ADDENDUM-6 ones and the three refused-file shapes of gate condition S1.
"""

from __future__ import annotations

import contextlib
import gc
import http.server
import logging
import threading
import tracemalloc
from collections.abc import Iterator
from typing import Any

import pytest
from audittrace_object_storage import (
    ObjectStorageConfig,
    StagedObject,
    create_provider,
)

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


#: What one request may leave behind: less than one part.
LEFT_BEHIND = 2 * MIB
XML = {"Content-Type": "application/xml"}
_S3 = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
CREATED = (
    f"<InitiateMultipartUploadResult {_S3}><Bucket>b</Bucket><Key>k</Key>"
    "<UploadId>u1</UploadId></InitiateMultipartUploadResult>"
).encode()
DENIED = (
    b"<Error><Code>QuotaExceeded</Code><Message>full</Message>"
    b"<Resource>/</Resource><RequestId>1</RequestId><HostId>h</HostId></Error>"
)


class StoreStub(http.server.BaseHTTPRequestHandler):
    """An S3 endpoint that keeps nothing and refuses the calls its server names."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None: ...

    def _answer(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve(self, call: str, ok: int, body: bytes = b"", **headers: str) -> None:
        left = int(self.headers.get("content-length") or 0)
        while left > 0:
            left -= len(self.rfile.read(min(left, PIECE)))
        if call in self.server.refuse:  # type: ignore[attr-defined]
            self.server.refused.append(call)  # type: ignore[attr-defined]
            self._answer(403, DENIED, **XML)
        else:
            self._answer(ok, body, **headers)

    def do_POST(self) -> None:
        if "uploadId=" in self.path:
            self._serve("complete", 200, CREATED, **XML)
        else:
            self._serve("create", 200, CREATED, **XML)

    def do_PUT(self) -> None:
        self._serve("part", 200, ETag='"e1"')

    def do_DELETE(self) -> None:
        self._serve("delete", 204)


@contextlib.contextmanager
def store_stub(refuse: set[str]) -> Iterator[Any]:
    """The real "aws" backend of the provider (the rig's) against the stub."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StoreStub)
    server.refuse = refuse  # type: ignore[attr-defined]
    server.refused = []  # type: ignore[attr-defined]
    with server:
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        with contextlib.ExitStack() as stopping:
            stopping.callback(server.shutdown)
            provider = create_provider(
                ObjectStorageConfig(
                    backend="aws",
                    region="us-east-1",
                    endpoint_url=f"http://127.0.0.1:{server.server_port}",
                    use_irsa=False,
                    access_key_id="a" * 8,
                    secret_access_key="b" * 8,
                )
            )
            yield provider, server


#: name -> (file sizes, the store calls refused)
REFUSING: dict[str, tuple[list[int], set[str]]] = {
    "part_refused_while_writing": ([5_300_000] * 9, {"part"}),
    "part_refused_at_the_seal": ([2_550_000] * 20, {"part"}),
    "commit_refused": ([5_300_000] * 9, {"complete"}),
    "commit_removal_abort_refused": ([5_300_000] * 9, {"complete", "delete"}),
}


@pytest.mark.parametrize("label", list(REFUSING))
def test_a_store_that_refuses_leaves_nothing_behind(
    client: Any, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    """Breaks if a failed call's part outlives it: the peak then grows request by
    request. The cyclic collector is off, so only reference counts free memory."""
    sizes, refuse = REFUSING[label]
    with store_stub(refuse) as (provider, server):
        monkeypatch.setattr(
            dependencies, "_create_object_storage_provider", lambda settings: provider
        )
        policy_of(monkeypatch, image_file_max_bytes=25_000_000)
        monkeypatch.setattr(Generated, "sizes", sizes)
        monkeypatch.setattr(rig_a3, "Body", Generated)
        seen: list[tuple[float, float]] = []
        codes: set[str | None] = set()
        with identity([]), contextlib.ExitStack() as tracing:
            logging.disable(logging.CRITICAL)
            tracing.callback(logging.disable, logging.NOTSET)
            drive(client, monkeypatch, Shape(0, {}, chunks=()))  # warm the client
            tracing.callback(gc.enable)
            gc.disable()
            tracemalloc.start()
            tracing.callback(tracemalloc.stop)
            for _ in range(3):
                tracemalloc.reset_peak()
                answer = drive(client, monkeypatch, Shape(0, {}, chunks=()))
                codes |= {item["code"] for item in answer.json()["items"]}
                status = answer.status
                del answer
                held, peak = tracemalloc.get_traced_memory()
                seen.append((round(held / MIB, 1), round(peak / MIB, 1)))
    print(f"B1 {label}: (held, peak) MiB per request {seen}")
    assert (status, codes) == (503, {"image_pipeline_unavailable"})
    assert set(server.refused) == refuse, "the store really refused"
    assert all(held < LEFT_BEHIND / MIB for held, _ in seen), seen
    assert all(peak < BOUND / MIB for _, peak in seen), seen
