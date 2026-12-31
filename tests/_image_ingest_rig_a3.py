"""IR-1 ADDENDUM-3 -- the rig of the refused-body tests (not a test module).

Every request is driven through the WHOLE application at the ASGI boundary
(``app(scope, receive, send)``), so a test holds for any mechanism. ``receive`` is scripted
and counts its calls: "no body byte was read" is a count, never a clock. The identity is the
real ``validate_jwt`` + ``require_user`` path with the JWKS read, the signature check and the
token cache replaced by counting fakes (no network, no Redis).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, patch

from sqlalchemy import select

from audittrace import auth, config, dependencies
from audittrace.config import Settings
from audittrace.db.models import InteractionRecord
from tests._image_ingest_rig import (
    BYTES_MARKER,
    NAME_MARKER,
    PATH,
    UPLOAD_SCOPE,
    USER,
    png,
)

#: Holds no user id: the log scrubber redacts every fragment of the token's own text.
TOKEN = "a3-opaque-bearer-value"
BOUNDARY = "a3-boundary"
MULTIPART = f"multipart/form-data; boundary={BOUNDARY}"
#: A text field value that must never reach a log line, a span, a label or a row.
TEXT_MARKER = "MARKER-fieldtext-52be"
COUNTER = "audittrace_image_ingest_body_refused_total"
LINE = "image_ingest.request_refused"
#: status -> the audit class of a body refused before the handler ran (the closed map).
BODY_REFUSALS = {
    413: "image_request_too_large",
    408: "image_request_body_timeout",
    422: "image_request_invalid",
    400: "image_request_malformed",
}
SMALL_CEILING = 2048


def _default(name: str) -> int:
    value = Settings.model_fields[name].default
    assert isinstance(value, int)
    return value


def part(name: str, data: bytes, *, as_file: bool = True) -> bytes:
    """One multipart body with one part; a file part carries the marker file name."""
    file_name = f'; filename="{NAME_MARKER}"' if as_file else ""
    head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"{file_name}\r\n'
    )
    kind = "Content-Type: image/png\r\n" if as_file else ""
    return (head + kind + "\r\n").encode() + data + f"\r\n--{BOUNDARY}--\r\n".encode()


@dataclass(frozen=True)
class Shape:
    """One way a request body is refused before the handler runs."""

    status: int
    answer: dict[str, Any]
    content_type: str = MULTIPART
    chunks: tuple[bytes, ...] | None = ()  # None: the body never arrives
    declared: int | None = None  # the Content-Length header; None: not declared
    env: dict[str, str] = field(default_factory=dict)
    reads_nothing: bool = False

    @property
    def failure(self) -> str:
        return BODY_REFUSALS[self.status]


def _too_large(ceiling: int) -> dict[str, Any]:
    text = f"a POST {PATH} request body exceeds the limit of {ceiling} bytes"
    return {"code": "image_request_too_large", "message": text}


_BIG = part("files", png(text=BYTES_MARKER) + b"\x00" * (2 * SMALL_CEILING))
_OTHER = part("other", png(text=BYTES_MARKER))
_TEXT = part("files", TEXT_MARKER.encode(), as_file=False)
_GARBAGE = (NAME_MARKER + TEXT_MARKER).encode()

SHAPES: dict[str, Shape] = {
    "declared_oversize": Shape(
        413,
        _too_large(_default("image_ingest_max_request_bytes")),
        declared=_default("image_ingest_max_request_bytes") + 1,
        reads_nothing=True,
    ),
    "streamed_oversize": Shape(
        413,
        _too_large(SMALL_CEILING),
        chunks=tuple(_BIG[i : i + 1024] for i in range(0, len(_BIG), 1024)),
        env={"AUDITTRACE_IMAGE_INGEST_MAX_REQUEST_BYTES": str(SMALL_CEILING)},
    ),
    "body_timeout": Shape(
        408,
        {"detail": "the request body was not received within 0 seconds"},
        chunks=None,
        env={"AUDITTRACE_IMAGE_INGEST_BODY_TIMEOUT_SECONDS": "0"},
    ),
    "no_files_part": Shape(
        422,
        {"type": "missing", "loc": ["body", "files"]},
        chunks=(_OTHER,),
        declared=len(_OTHER),
    ),
    "files_as_text": Shape(
        422,
        {"type": "value_error", "loc": ["body", "files", 0]},
        chunks=(_TEXT,),
        declared=len(_TEXT),
    ),
    "no_boundary": Shape(
        400,
        {"detail": "Missing boundary in multipart."},
        content_type="multipart/form-data",
        chunks=(_GARBAGE,),
        declared=len(_GARBAGE),
    ),
    "broken_multipart": Shape(
        400,
        {"detail": "Invalid multipart data."},
        chunks=(_GARBAGE,),
        declared=len(_GARBAGE),
    ),
}
GOOD = Shape(
    202, {}, chunks=(part("files", png()),), declared=len(part("files", png()))
)


class Body:
    """The scripted ``receive`` of one request."""

    def __init__(self, shape: Shape, events: list[str]) -> None:
        self._left = None if shape.chunks is None else list(shape.chunks)
        self._events = events
        self.reads = 0

    async def __call__(self) -> dict[str, Any]:
        self.reads += 1
        self._events.append("read")
        if self._left is None:
            await asyncio.Event().wait()
        if self._left:
            chunk = self._left.pop(0)
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": bool(self._left),
            }
        return {"type": "http.request", "body": b"", "more_body": False}


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes
    reads: int
    events: list[str]

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def trace_id(self) -> str | None:
        return self.headers.get("x-trace-id")


class Identity:
    """The counting fakes behind the real auth path."""

    def __init__(self, events: list[str], sub: str, scope: str, verifies: bool) -> None:
        self.events = events
        self.payload = {"sub": sub, "scope": scope}
        self.verifies = verifies
        self.jwks_reads = 0
        self.signature_checks = 0
        self.cache_reads = 0
        self.cached: dict[str, Any] = {}

    async def jwks(self, *args: Any, **kwargs: Any) -> list[Any]:
        self.jwks_reads += 1
        return ["fake-key"]

    def decode(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.signature_checks += 1
        self.events.append("token")
        if not self.verifies:
            raise auth.JWTError("signature does not verify")
        return dict(self.payload)

    def get(self, key: str) -> Any:
        self.cache_reads += 1
        return self.cached.get(key)

    def put(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self.cached[key] = value


@contextmanager
def identity(
    events: list[str], *, scope: str = UPLOAD_SCOPE, verifies: bool = True
) -> Iterator[Identity]:
    who = Identity(events, USER, scope, verifies)
    with ExitStack() as stack:
        settings = stack.enter_context(patch("audittrace.auth.get_settings"))
        settings.return_value = MagicMock(auth_enabled=True, auth_required=True)
        stack.enter_context(patch("audittrace.auth._get_jwks_keys", who.jwks))
        stack.enter_context(
            patch("audittrace.auth._decode_jwt_with_allowed_issuers", who.decode)
        )
        stack.enter_context(patch("audittrace.auth.get_token_cache", lambda: who))
        yield who


def drive(
    client: Any,
    monkeypatch: Any,
    shape: Shape,
    events: list[str] | None = None,
    *,
    token: str | None = TOKEN,
    query: str = "",
) -> Answer:
    """Send one request of ``shape`` through the whole application."""
    for name, value in shape.env.items():
        monkeypatch.setenv(name, value)
    config.get_settings.cache_clear()
    events = [] if events is None else events
    body = Body(shape, events)
    headers = [(b"content-type", shape.content_type.encode()), (b"host", b"testserver")]
    if shape.declared is not None:
        headers.append((b"content-length", str(shape.declared).encode()))
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": PATH, "raw_path": PATH.encode(), "root_path": "",
        "query_string": query.encode(), "headers": headers,
        "server": ("testserver", 80), "client": ("testclient", 50000),
    }  # fmt: skip
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def run() -> None:
        # 120 s is a hang guard for a broken build, never an assertion
        await asyncio.wait_for(client.app(scope, body, send), 120)

    assert client.portal is not None
    client.portal.call(run)
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1, f"{len(starts)} response starts"
    answered = {k.decode().lower(): v.decode() for k, v in starts[0].get("headers", [])}
    data = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return Answer(starts[0]["status"], answered, data, body.reads, events)


async def _all_rows() -> list[InteractionRecord]:
    sessions = dependencies.get_postgres_factory().get_session_factory()
    async with sessions() as session:
        return list((await session.execute(select(InteractionRecord))).scalars())


def rows(client: Any) -> list[InteractionRecord]:
    """EVERY stored ``interactions`` row, whatever its event class."""
    assert client.portal is not None
    return list(client.portal.call(_all_rows))


def points(rig: Any) -> list[tuple[str, dict[str, Any], Any]]:
    """Every data point the rig's meter recorded: name, labels, value."""
    data = rig.reader.get_metrics_data()
    out: list[tuple[str, dict[str, Any], Any]] = []
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                out.extend(
                    (metric.name, dict(p.attributes or {}), p.value)
                    for p in metric.data.data_points
                )
    return out


def refusal_lines(rig: Any) -> list[dict[str, Any]]:
    """The parsed JSON lines of the one refusal message."""
    parsed = [json.loads(line) for line in rig.handler.lines]
    return [line for line in parsed if line.get("message") == LINE]
