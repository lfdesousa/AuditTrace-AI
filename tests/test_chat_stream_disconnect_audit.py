# ruff: noqa: F811
"""A streamed chat attempt leaves exactly one audit row even when the client leaves.

ADR-029 completeness. Every stream error arm used to YIELD the error frame and
persist the failed row AFTER the yield. A client that reads the error frame and
closes the connection cancels the response task at that yield, so the persist
after it never ran: the client saw an error, the ``interactions`` table kept no
row. The same exposure sat on the success path (persist after ``[DONE]``).

These tests drive the real ASGI app with the scope uvicorn sends
(``spec_version`` 2.3, so Starlette's disconnect listener is armed) and a
``receive`` that answers ``http.disconnect`` as soon as the first body chunk
has been sent. A stream that is fully consumed was already covered by
``test_chat_tools_nonstream_upstream_audit.py`` and
``test_chat_unsupported_content_error.py`` (pinned again here as R4/R5).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field

import httpx
import pytest
from sqlalchemy import select

from audittrace.db.models import InteractionRecord
from audittrace.dependencies import get_postgres_factory
from audittrace.identity import SENTINEL_SUBJECT
from audittrace.routes.chat import FAILURE_UPSTREAM_ERROR, _emit_sse_error_frame
from tests.test_chat_proxy import (
    _patch_async_client,
    _patch_tool_loop_client,
    _RaisingStreamClient,
    _SeqStreamCtx,
    _SeqStreamResponse,
    _SequencedStreamClient,
    _sse_content_lines,
)
from tests.test_chat_tools_nonstream_upstream_audit import (  # noqa: F401 (fixtures)
    LLAMA_CONTEXT_EXCEEDED_BODY,
    _json_client,
    inject_mode,
    tools_mode,
)

MODEL = "hosted-model-a"
PROMPT = "Summarise the quarterly numbers."
TICKS_AFTER_DISCONNECT = 50  # event-loop turns, not wall-clock


@dataclass
class _Reply:
    start_headers: dict[str, str] = field(default_factory=dict)
    chunks: list[bytes] = field(default_factory=list)


def _chat_body(*, stream: bool) -> bytes:
    return json.dumps(
        {
            "model": MODEL,
            "messages": [{"role": "user", "content": PROMPT}],
            "project": "AuditTrace",
            "stream": stream,
        }
    ).encode()


async def _drive_and_disconnect(
    app,
    session_id: str,
    *,
    after_chunk_containing: bytes | None = None,
    disconnect: bool = True,
    on_send=None,
    hang_send_after_disconnect: bool = False,
) -> _Reply:
    """POST a streamed chat through the ASGI app; disconnect after a chunk.

    Disconnects right after the first body chunk, or (when given) right after
    the first chunk that contains ``after_chunk_containing``. ``disconnect=False``
    never disconnects (a client that reads to the end). ``on_send`` is called with
    every non-empty body chunk, in order, so a test can interleave the stream with
    other events. ``hang_send_after_disconnect`` makes the ``send`` of the chunk that
    triggers the disconnect never return: the response task is cancelled while the
    generator is parked at its ``yield`` (the client left with that frame in flight).
    """
    payload = _chat_body(stream=True)
    reply = _Reply()
    disconnect_now = asyncio.Event()
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnect_now.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            reply.start_headers = {
                k.decode().lower(): v.decode() for k, v in message["headers"]
            }
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                reply.chunks.append(body)
                if on_send is not None:
                    on_send(body)
                if disconnect and (
                    after_chunk_containing is None or after_chunk_containing in body
                ):
                    disconnect_now.set()
                    if hang_send_after_disconnect:
                        await asyncio.Event().wait()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-session-id", session_id.encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    # Let anything the disconnect left pending (generator finalisation, an
    # in-flight persist) run: a bounded number of loop turns, not a sleep.
    for _ in range(TICKS_AFTER_DISCONNECT):
        await asyncio.sleep(0)
    return reply


async def _rows_for(session_id: str) -> list[InteractionRecord]:
    pg = get_postgres_factory()
    async with pg.get_session_factory()() as db:
        result = await db.execute(
            select(InteractionRecord)
            .where(InteractionRecord.session_id == session_id)
            .order_by(InteractionRecord.id)
        )
        return list(result.scalars().all())


def _assert_failed_row(rows, reply: _Reply, failure_class: str) -> None:
    assert len(rows) == 1, f"expected exactly one audit row, got {len(rows)}"
    row = rows[0]
    assert row.status == "failed"
    assert row.failure_class == failure_class
    assert row.model == MODEL
    assert row.user_id == SENTINEL_SUBJECT
    assert row.trace_id
    assert row.trace_id == reply.start_headers["x-trace-id"]


def _new_session() -> str:
    return f"sess-disc-{uuid.uuid4().hex[:12]}"


def _patched(fake):
    return _patch_async_client(fake), _patch_tool_loop_client(fake)


MODES = ["tools_mode", "inject_mode"]

ERROR_ARMS = [
    pytest.param(
        lambda: _json_client(400, LLAMA_CONTEXT_EXCEEDED_BODY),
        FAILURE_UPSTREAM_ERROR,
        id="upstream-400",
    ),
    pytest.param(
        lambda: _RaisingStreamClient(httpx.ReadTimeout("idle")),
        "proxy_timeout",
        id="timeout",
    ),
    pytest.param(
        lambda: _RaisingStreamClient(httpx.ConnectError("refused")),
        "upstream_unreachable",
        id="connect-error",
    ),
    pytest.param(
        lambda: _RaisingStreamClient(RuntimeError("boom")),
        "internal_error",
        id="internal-error",
    ),
]


class TestStreamErrorArmsPersistBeforeTheFrame:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("make_fake, failure_class", ERROR_ARMS)
    async def test_client_leaves_after_first_error_frame_row_still_written(
        self, request, client, app, mode, make_fake, failure_class
    ):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = make_fake()
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            reply = await _drive_and_disconnect(app, session_id)
        assert reply.chunks, (
            "the error frame must have been sent before the client left"
        )
        assert b'"error"' in reply.chunks[0]
        _assert_failed_row(await _rows_for(session_id), reply, failure_class)


class TestSuccessPathDisconnect:
    @pytest.mark.parametrize("mode", MODES)
    async def test_client_leaves_after_done_success_row_still_written(
        self, request, client, app, mode
    ):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = _SequencedStreamClient([_sse_content_lines(["Hel", "lo"], model=MODEL)])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            reply = await _drive_and_disconnect(
                app, session_id, after_chunk_containing=b"[DONE]"
            )
        assert b"[DONE]" in reply.chunks[-1]
        rows = await _rows_for(session_id)
        assert len(rows) == 1
        assert rows[0].status == "success"
        assert rows[0].model == MODEL
        assert rows[0].user_id == SENTINEL_SUBJECT
        assert rows[0].trace_id == reply.start_headers["x-trace-id"]


class TestFullyConsumedStreamsStayGreen:
    # R4 / R5 pins: behaviour that did not change.
    @pytest.mark.parametrize("mode", MODES)
    async def test_non_stream_400_one_failed_row(self, request, client, mode):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = _json_client(400, LLAMA_CONTEXT_EXCEEDED_BODY)
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            response = client.post(
                "/v1/chat/completions",
                json=json.loads(_chat_body(stream=False)),
                headers={"X-Session-Id": session_id},
            )
        assert response.status_code == 400
        rows = await _rows_for(session_id)
        assert len(rows) == 1
        assert (rows[0].status, rows[0].failure_class) == (
            "failed",
            FAILURE_UPSTREAM_ERROR,
        )

    @pytest.mark.parametrize("mode", MODES)
    async def test_consumed_200_stream_one_success_row(self, request, client, mode):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = _SequencedStreamClient([_sse_content_lines(["ok"], model=MODEL)])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            response = client.post(
                "/v1/chat/completions",
                json=json.loads(_chat_body(stream=True)),
                headers={"X-Session-Id": session_id},
            )
        assert response.status_code == 200
        rows = await _rows_for(session_id)
        assert len(rows) == 1 and rows[0].status == "success"

    @pytest.mark.parametrize("mode", MODES)
    async def test_error_frame_bytes_unchanged_for_upstream_400(
        self, request, client, mode
    ):
        request.getfixturevalue(mode)
        fake = _json_client(400, LLAMA_CONTEXT_EXCEEDED_BODY)
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            response = client.post(
                "/v1/chat/completions",
                json=json.loads(_chat_body(stream=True)),
                headers={"X-Session-Id": _new_session()},
            )
        assert response.content == _emit_sse_error_frame(
            FAILURE_UPSTREAM_ERROR, "llama-server returned status 400", 502
        )


class TestEndOfStreamFramesDoNotWaitForLangfuse:
    """The Postgres row gates the trailing frames (ADR-029); the Langfuse call does not."""

    @pytest.mark.parametrize("mode", MODES)
    async def test_done_is_sent_before_the_langfuse_call_starts(
        self, request, client, app, monkeypatch, mode
    ):
        from audittrace.routes import chat

        request.getfixturevalue(mode)
        events: list[str] = []

        async def slow_langfuse(**_kwargs):
            events.append("langfuse-start")
            await asyncio.sleep(0)  # an await point: the real call does network I/O

        monkeypatch.setattr(chat, "_record_langfuse_output", slow_langfuse)
        fake = _SequencedStreamClient([_sse_content_lines(["Hel", "lo"], model=MODEL)])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            await _drive_and_disconnect(
                app,
                _new_session(),
                disconnect=False,
                on_send=lambda b: events.append("DONE" if b"[DONE]" in b else "frame"),
            )
        assert "DONE" in events and "langfuse-start" in events
        assert events.index("DONE") < events.index("langfuse-start"), events


# ---------------------------------------------------------------------------
# A client that leaves mid-stream (operator ruling): one failed row, class
# ``client_disconnected``, the text the client received, the cancellation
# always re-raised.
# ---------------------------------------------------------------------------

STALL = "__stall__"
CLIENT_DISCONNECTED = "client_disconnected"


class _StallingResponse(_SeqStreamResponse):
    """Yields its lines, and waits forever at the ``STALL`` marker (an upstream
    that went quiet mid-answer: the generator is parked on an await)."""

    async def aiter_lines(self):
        for line in self._lines:
            if line == STALL:
                await asyncio.Event().wait()
            yield line


class _StallingCtx(_SeqStreamCtx):
    async def __aenter__(self):
        return _StallingResponse(self._lines, self._status, self._body)


class _StallingClient(_SequencedStreamClient):
    def stream(self, method, url, json=None, **kwargs):
        ctx = super().stream(method, url, json=json, **kwargs)
        return _StallingCtx(ctx._lines, ctx._status, ctx._body)


def _received_text(reply: _Reply) -> str:
    """The content deltas the client actually received, concatenated."""
    text = ""
    for chunk in reply.chunks:
        for line in chunk.decode().splitlines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            data = json.loads(line[6:])
            for choice in data.get("choices") or []:
                text += (choice.get("delta") or {}).get("content") or ""
    return text


class TestMidStreamClientDisconnect:
    @pytest.mark.parametrize("mode", MODES)
    async def test_upstream_quiet_after_first_chunk_one_disconnect_row(
        self, request, client, app, mode
    ):
        request.getfixturevalue(mode)
        session_id = _new_session()
        lines = _sse_content_lines(["Hel", "lo"], model=MODEL)
        fake = _StallingClient([[lines[0], STALL, *lines[1:]]])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            reply = await _drive_and_disconnect(app, session_id)
        rows = await _rows_for(session_id)
        assert len(rows) == 1, f"expected exactly one audit row, got {len(rows)}"
        row = rows[0]
        assert (row.status, row.failure_class) == ("failed", CLIENT_DISCONNECTED)
        assert row.answer == "Hel" == _received_text(reply)
        assert row.model == MODEL
        assert row.user_id == SENTINEL_SUBJECT
        assert row.session_id == session_id
        assert row.trace_id == reply.start_headers["x-trace-id"]
        assert row.question == PROMPT
        assert row.duration_ms is not None
        assert b"client_disconnected" not in b"".join(reply.chunks)

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "marker",
        [b'"Hel"', b'"lo"', b"finish_reason", b'"usage"'],
        ids=["first-chunk", "last-chunk", "finish", "usage"],
    )
    async def test_every_disconnect_point_leaves_exactly_one_row(
        self, request, client, app, mode, marker
    ):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = _SequencedStreamClient([_sse_content_lines(["Hel", "lo"], model=MODEL)])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            reply = await _drive_and_disconnect(
                app, session_id, after_chunk_containing=marker
            )
        rows = await _rows_for(session_id)
        assert len(rows) == 1, f"expected exactly one audit row, got {len(rows)}"
        row = rows[0]
        assert row.model == MODEL and row.user_id == SENTINEL_SUBJECT
        assert row.trace_id == reply.start_headers["x-trace-id"]
        if row.status == "failed":
            # the client left before the success row was written
            assert row.failure_class == CLIENT_DISCONNECTED
            assert row.answer == _received_text(reply)
        else:
            # the success row was already written: the disconnect adds nothing
            assert (row.status, row.failure_class) == ("success", None)
            assert row.answer == "Hello"

    @pytest.mark.parametrize("mode", MODES)
    async def test_after_the_success_row_a_late_disconnect_adds_no_row(
        self, request, client, app, mode
    ):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = _SequencedStreamClient([_sse_content_lines(["Hel", "lo"], model=MODEL)])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            # tools mode releases finish/usage/[DONE] only after the row; the
            # client leaves on the first of them.
            marker = b"finish_reason" if mode == "tools_mode" else b"[DONE]"
            await _drive_and_disconnect(app, session_id, after_chunk_containing=marker)
        rows = await _rows_for(session_id)
        assert len(rows) == 1
        assert (rows[0].status, rows[0].failure_class) == ("success", None)

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_full_stream_is_unchanged_and_writes_one_success_row(
        self, request, client, app, mode
    ):
        request.getfixturevalue(mode)
        session_id = _new_session()
        fake = _SequencedStreamClient([_sse_content_lines(["Hel", "lo"], model=MODEL)])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            reply = await _drive_and_disconnect(app, session_id, disconnect=False)
        body = b"".join(reply.chunks)
        assert _received_text(reply) == "Hello"
        assert body.rstrip().endswith(b"data: [DONE]")
        assert b"client_disconnected" not in body and b'"error"' not in body
        rows = await _rows_for(session_id)
        assert len(rows) == 1 and rows[0].status == "success"
        assert rows[0].answer == "Hello"

    @pytest.mark.parametrize("mode", MODES)
    async def test_client_leaves_with_a_frame_in_flight_that_frame_is_in_the_row(
        self, request, client, app, mode, caplog
    ):
        # The generator is parked at the yield of the first content frame when the
        # response task is cancelled, so it is closed there (GeneratorExit): the
        # text of that very frame must already be in the answer.
        request.getfixturevalue(mode)
        session_id = _new_session()
        lines = _sse_content_lines(["Hel", "lo"], model=MODEL)
        fake = _StallingClient([[lines[0], STALL, *lines[1:]]])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            reply = await _drive_and_disconnect(
                app, session_id, hang_send_after_disconnect=True
            )
        rows = await _rows_for(session_id)
        assert len(rows) == 1, f"expected exactly one audit row, got {len(rows)}"
        assert (rows[0].status, rows[0].failure_class) == (
            "failed",
            CLIENT_DISCONNECTED,
        )
        assert rows[0].answer == "Hel" == _received_text(reply)
        # closing the parked generator after the request is not an error of the request
        assert "Unhandled exception" not in caplog.text

    @pytest.mark.parametrize("exc_type", [GeneratorExit, asyncio.CancelledError])
    @pytest.mark.parametrize("mode", MODES)
    async def test_each_disconnect_arm_reraises_what_it_caught(
        self, request, client, app, monkeypatch, mode, exc_type
    ):
        # Starlette's own cancel scope re-cancels the response task even when an arm
        # swallows the exception, and ``aclose()`` cannot tell a ``return`` from a
        # re-raise, so the route-level tests cannot pin "always re-raised". Here the
        # generator is driven directly: an exception thrown into it at a yield must
        # come back out (a swallowed one ends the generator: StopAsyncIteration).
        # Neuter: ``raise`` -> ``return`` in either arm turns this RED.
        from audittrace.routes import chat as chat_module

        request.getfixturevalue(mode)
        captured: list = []

        async def _empty():
            return
            yield b""  # pragma: no cover - makes this an async generator

        def _capture(_session_id, body):
            captured.append(body)
            return _empty()

        monkeypatch.setattr(chat_module, "stream_with_bound_session", _capture)
        monkeypatch.setattr(
            chat_module, "stream_with_bound_message_id", lambda _mid, body: body
        )
        session_id = _new_session()
        lines = _sse_content_lines(["Hel", "lo"], model=MODEL)
        fake = _StallingClient([[lines[0], STALL, *lines[1:]]])
        p_chat, p_loop = _patched(fake)
        with p_chat, p_loop:
            await _drive_and_disconnect(app, session_id, disconnect=False)
            (stream,) = captured
            async for frame in stream:
                if b"Hel" in frame:
                    break  # parked at the yield of the first content frame
            with pytest.raises(exc_type):
                await stream.athrow(exc_type)
        rows = await _rows_for(session_id)
        assert len(rows) == 1, f"expected exactly one audit row, got {len(rows)}"
        assert (rows[0].status, rows[0].failure_class) == (
            "failed",
            CLIENT_DISCONNECTED,
        )
        assert rows[0].answer == "Hel"
