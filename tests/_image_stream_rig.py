"""IR-1 step 4 -- the rig of the streaming intake route tests (not a test module).

``RecordingProvider`` is the in-memory store with its staged writes recorded on the same
event list as the body reads, so a test reads the ORDER of a request (no clock).
"""

from __future__ import annotations

import dataclasses
from typing import Any

from audittrace_object_storage import StagedObject

from audittrace import dependencies
from audittrace.services.request_limits import policy as request_limits
from tests._image_ingest_rig_a3 import BOUNDARY, Body, Shape
from tests._image_store_families import DictProvider
from tests.fakes.staged import MemoryStagedObject


class Tracked(MemoryStagedObject):
    """A staged write that records its calls; ``fail_at`` makes one backend call fail."""

    def __init__(
        self,
        provider: RecordingProvider,
        bucket: str,
        key: str,
        content_type: str | None,
    ) -> None:
        super().__init__(
            bucket,
            key,
            lambda data: provider.objects.__setitem__(
                (bucket, key), (data, content_type)
            ),
        )
        self.provider = provider

    def write(self, piece: bytes) -> None:
        self.provider.fail("write")
        super().write(piece)

    def commit(self) -> None:
        self.provider.events.append("commit")
        self.provider.fail("commit")
        super().commit()

    def abort(self) -> None:
        self.provider.events.append("abort")
        super().abort()


class RecordingProvider(DictProvider):
    def __init__(self, events: list[str] | None = None) -> None:
        super().__init__()
        self.events: list[str] = [] if events is None else events
        self.staged: list[Tracked] = []
        #: (bucket, key) of every removal asked for
        self.removed: list[tuple[str, str]] = []
        #: backend call name -> how many of the next calls fail
        self.failures: dict[str, int] = {}

    def fail(self, name: str) -> None:
        if self.failures.get(name, 0) > 0:
            self.failures[name] -= 1
            raise OSError(f"{name} refused")

    def staged_put(
        self, bucket: str, key: str, content_type: str | None = None
    ) -> StagedObject:
        self.events.append("open")
        self.fail("open")
        staged = Tracked(self, bucket, key, content_type)
        self.staged.append(staged)
        return staged

    def remove_object(self, bucket: str, key: str) -> None:
        self.removed.append((bucket, key))
        super().remove_object(bucket, key)

    @property
    def states(self) -> list[str]:
        return [staged._state for staged in self.staged]


def install(monkeypatch: Any, events: list[str] | None = None) -> RecordingProvider:
    provider = RecordingProvider(events)
    monkeypatch.setattr(
        dependencies, "_create_object_storage_provider", lambda settings: provider
    )
    return provider


def policy_of(monkeypatch: Any, **fields: int) -> None:
    """The request limits in force for this test: the defaults with ``fields`` changed."""
    value = dataclasses.replace(request_limits.DEFAULTS, **fields)
    monkeypatch.setattr(request_limits, "in_force", lambda: value)


def file_part(data: bytes, name: str = "files", claim: str = "image/png") -> bytes:
    head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"; '
        f'filename="f"\r\nContent-Type: {claim}\r\n\r\n'
    )
    return head.encode() + data + b"\r\n"


CLOSING = f"--{BOUNDARY}--\r\n".encode()


def shape(body: bytes, *, piece: int = 4096, **more: Any) -> Shape:
    chunks = tuple(body[i : i + piece] for i in range(0, len(body), piece))
    return Shape(0, {}, chunks=chunks, declared=None, **more)


class HangingBody(Body):
    """The chunks, each announcing more, then nothing: the deadline must end it."""

    async def __call__(self) -> dict[str, Any]:
        if self._left:
            self.reads += 1
            chunk = self._left.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": True}
        self._left = None
        return await super().__call__()


class GoneBody(Body):
    """The chunks, each announcing more, then the client goes away."""

    async def __call__(self) -> dict[str, Any]:
        self.reads += 1
        if self._left:
            chunk = self._left.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": True}
        return {"type": "http.disconnect"}
