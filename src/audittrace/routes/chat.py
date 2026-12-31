"""Chat completions route — memory augmentation + llama-server proxy (ADR-024).

Receives OpenAI-compatible chat requests, augments the system message with
4-layer memory context, and forwards the *raw* request dict to llama-server.
Pass-through is intentional: every field on the inbound payload (``tools``,
``tool_choice``, ``tool_calls``, ``tool_call_id``, ``name``, ``function_call``,
``response_format``, …) is preserved so the OpenAI tool-calling protocol works
end-to-end. A strict Pydantic schema would silently strip unknown fields and
break the tool workflow — see ADR-024 for the regression history.

Spans are produced by an explicit ``@observe``-decorated memory build helper
that returns a ``trace_id`` value. The streaming generator runs *after* the
request handler returns, so we cannot rely on a context-manager span being
open during stream consumption — instead we update the trace via Langfuse's
ingestion API with the captured ``trace_id`` once the stream ends.
"""

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import StreamingResponse
from opentelemetry import trace
from opentelemetry.trace import Span
from pydantic import SecretStr
from starlette.background import BackgroundTask

# Side-effect import so the four @register_memory_tool decorators run at
# module import time — memory tools have to be in the registry before any
# request reaches ``chat_completions``.
import audittrace.tools.memory_handlers  # noqa: F401
from audittrace import telemetry
from audittrace.auth import require_user, validate_jwt
from audittrace.config import Settings, get_settings
from audittrace.db.models import InteractionRecord, ToolCall
from audittrace.dependencies import get_context_builder, get_postgres_factory
from audittrace.identity import UserContext
from audittrace.logging_config import log_call, reset_langgraph_step, scrub_text
from audittrace.media import (
    classify_refusal,
    digest_input_media,
    redact_media_payloads,
)
from audittrace.media.payload_scrub import scrub_strings
from audittrace.routes import _model_catalogue_check as catalogue_check
from audittrace.routes import _upstream_errors as upstream_errors
from audittrace.routes._llama_client import LLAMA_HTTPX_LIMITS, llama_auth_headers
from audittrace.routes._memory_tool_loop import (
    PendingToolCall,
    _execute_memory_tool,
    _extract_assistant_message,
    _extract_tool_calls,
    _is_tool_parse_error_500,
    _post_with_tool_parse_retry,
    _sanitise_assistant_tool_calls,
    _split_tool_calls_by_type,
    _tool_call_signatures,
    run_memory_tool_loop,
)
from audittrace.routes._message_id_bind import (
    bound_message_id,
    current_message_id,
    header_message_id,
    stream_with_bound_message_id,
)
from audittrace.routes._model_route import (
    ModelRouteRefused,
    ResolvedChatRoute,
    resolve_chat_route,
    upstream_host,
)
from audittrace.routes._native_tool_calls import (
    NativeCallStreamFilter,
    tool_call_dialect_for,
)
from audittrace.routes._native_tool_turn import apply_to_body, finish_stream_turn
from audittrace.routes._session_bind import (
    header_session_id,
    stream_with_bound_session,
)
from audittrace.routes._sources_trailer import build_sources_trailer
from audittrace.routes._stream_reply import StreamReplyCheck
from audittrace.services.console_store._context import bound_session_id
from audittrace.services.context_builder import (
    ContextBuilderService,
    build_ambient_context,
)
from audittrace.tools import tools_visible_to

_tracer = trace.get_tracer(__name__)

# X-TRACE-ID D1: ONE trace-id derivation. This name is kept (call sites in
# audit.py / mcp.py / the tests import it) as an ALIAS of the same object,
# pinned by identity in tests/test_x_trace_id_header.py.
_current_trace_id_hex = telemetry.current_trace_id_hex

# Failure taxonomy (ADR-033 seed). Stored verbatim in
# ``interactions.failure_class``. Kept as module-level constants rather than
# an Enum so call sites read as plain strings and the value written to
# Postgres is copy-pasteable in SQL audit queries.
FAILURE_PROXY_TIMEOUT = "proxy_timeout"
FAILURE_UPSTREAM_ERROR = "upstream_error"
FAILURE_UPSTREAM_UNREACHABLE = "upstream_unreachable"
FAILURE_INTERNAL_ERROR = "internal_error"
FAILURE_REQUEST_REFUSED = "request_refused"
# The client left before the stream ended (operator ruling 2026-12-03): the row keeps
# the partial answer it was sent. Additive value of the closed set; no migration
# (``interactions.failure_class`` is String(32)).
FAILURE_CLIENT_DISCONNECTED = "client_disconnected"
# The model catalogue cannot be read: no model may be used (String(32) column).
FAILURE_MODEL_CATALOGUE_UNAVAILABLE = "model_catalogue_unavailable"


def _openai_error_body(
    message: str,
    code: str,
    *,
    type_: str = "api_error",
    param: str | None = None,
    **extensions: Any,
) -> dict[str, Any]:
    """Build an error body that is a strict superset of OpenAI's shape.

    OpenAI's canonical error body is
    ``{"error": {"message", "type", "param", "code"}}``. We keep those
    four keys with OpenAI-compatible semantics so any OpenAI SDK parses
    the error unchanged. AuditTrace-specific extensions
    (``status``, ``operator_hint``, ``trace_id``,
    ``user_facing_message``) are added as NET-NEW keys — a client that
    only reads the four OpenAI keys keeps working.

    See ``feedback_openai_schema_inviolate`` memory for the principle:
    OpenAI compatibility is the project's integration fan-in and the
    thing that keeps us in the race; every error-shape change must
    preserve it.
    """
    body: dict[str, Any] = {
        "message": message,
        "type": type_,
        "param": param,
        "code": code,
    }
    body.update(extensions)
    return {"error": body}


# ──────────────── Stream helpers (backlog #01) ─────────────────────────


@dataclass
class _StreamState:
    """Mutable accumulator for SSE stream parsing."""

    chunks: list[str] = field(default_factory=list)
    tool_calls_acc: dict[int, dict[str, Any]] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str | None = None
    id: str | None = None
    created: int | None = None
    finish_reason: str | None = None
    done_seen: bool = False
    # True once the upstream reported THAT count (a ``usage`` key or llama.cpp
    # ``timings``): lets telemetry tell "not reported" from a real 0, per count.
    prompt_reported: bool = False
    completion_reported: bool = False


def _accumulate_chunk(state: _StreamState, chunk: dict[str, Any]) -> None:
    """Extract metadata, content, tool_calls, and usage from a parsed SSE chunk."""
    if not state.model and chunk.get("model"):
        state.model = chunk["model"]
    if not state.id and chunk.get("id"):
        state.id = chunk["id"]
    if not state.created and chunk.get("created"):
        state.created = chunk["created"]
    choices = chunk.get("choices") or []
    if choices:
        choice0 = choices[0]
        if choice0.get("finish_reason"):
            state.finish_reason = choice0["finish_reason"]
        delta = choice0.get("delta") or {}
        content = delta.get("content")
        if content:
            state.chunks.append(content)
        # Accumulate streamed tool_calls by index — fragments
        # of function.arguments arrive across many chunks.
        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            if idx not in state.tool_calls_acc:
                state.tool_calls_acc[idx] = {
                    "id": tc.get("id", ""),
                    "type": tc.get("type", "function"),
                    "function": {
                        "name": "",
                        "arguments": "",
                    },
                }
            entry = state.tool_calls_acc[idx]
            if tc.get("id"):
                entry["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                entry["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                entry["function"]["arguments"] += fn["arguments"]
    usage = chunk.get("usage") or {}
    if usage:
        state.prompt_reported = state.prompt_reported or "prompt_tokens" in usage
        state.completion_reported = (
            state.completion_reported or "completion_tokens" in usage
        )
        state.prompt_tokens = usage.get("prompt_tokens", state.prompt_tokens)
        state.completion_tokens = usage.get(
            "completion_tokens", state.completion_tokens
        )
    timings = chunk.get("timings") or {}
    if timings:
        state.prompt_reported = state.completion_reported = True
        cache_n = int(timings.get("cache_n", 0) or 0)
        prompt_n = int(timings.get("prompt_n", 0) or 0)
        predicted_n = int(timings.get("predicted_n", 0) or 0)
        if state.prompt_tokens == 0:
            state.prompt_tokens = cache_n + prompt_n
        if state.completion_tokens == 0:
            state.completion_tokens = predicted_n


def _build_synthetic_usage_chunk(state: _StreamState, requested_model: str) -> bytes:
    """Build the synthetic usage SSE chunk emitted after the stream ends."""
    usage_chunk: dict[str, Any] = {
        "id": state.id or "chatcmpl-sovereign",
        "object": "chat.completion.chunk",
        "created": state.created or 0,
        "model": state.model or requested_model,
        "choices": [],
        "usage": {
            "prompt_tokens": state.prompt_tokens,
            "completion_tokens": state.completion_tokens,
            "total_tokens": state.prompt_tokens + state.completion_tokens,
        },
    }
    return ("data: " + json.dumps(usage_chunk) + "\n\n").encode()


def _emit_sse_error_frame(failure_class: str, message: str, status: int) -> bytes:
    """Build an SSE error frame + [DONE] terminator for streaming errors."""
    err_body = _openai_error_body(message=message, code=failure_class, status=status)
    return ("data: " + json.dumps(err_body) + "\n\n" + "data: [DONE]\n\n").encode()


# Optional Langfuse decorator + client lookup. The package is in requirements
# but the @observe path is a soft dependency — when Langfuse is disabled or
# the import fails for any reason, we fall back to a no-op decorator and a
# null trace_id so the proxy keeps working unchanged.
try:
    from langfuse import get_client as _lf_get_client
    from langfuse import observe as _lf_observe

    _LANGFUSE_AVAILABLE = True
except Exception:  # pragma: no cover - optional dep path
    _LANGFUSE_AVAILABLE = False

    def _lf_observe(*args: Any, **kwargs: Any) -> Any:
        def deco(fn: Any) -> Any:
            return fn

        if args and callable(args[0]):
            return args[0]
        return deco

    def _lf_get_client() -> None:
        return None


logger = logging.getLogger(__name__)

router = APIRouter()


def _compute_session_id(source: str, first_user_content: str, user_id: str) -> str:
    """Deterministic session id grouping all turns of the same conversation.

    Format: ``{source}-{YYYY-MM-DD}-{sha256(source|date|user_id|first)}``
    where the trailing component is the full 64-char SHA-256 hex digest
    (256 bits). Stable across requests so Langfuse can cluster traces by
    session and PostgreSQL ``interactions.session_id`` correlates rows.

    DESIGN §15 Phase 2: ``user_id`` (Keycloak ``sub``) is mixed into the
    hash so two users with identical ``(source, date, first_message)``
    can never produce the same session id — a correctness invariant
    once multi-user traffic lands.

    Backlog #04: hash widened from 128 → 256 bits on 2026-05-04. The
    ``interactions.session_id`` column is TEXT; old (shorter) ids remain
    valid identifiers, only new sessions get the longer form.
    """
    today = date.today().isoformat()
    raw = f"{source}|{today}|{user_id}|{first_user_content}"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()  # full 64 hex chars / 256 bits
    return f"{source}-{today}-{h}"


def _resolve_session_id(
    request: Request, source: str, first_user_content: str, user_id: str
) -> str:
    """Resolve the ``session_id`` for this request (FLEET-ROUTE Gate #6).

    Precedence:
      1. ``X-Session-Id`` request header — lets a caller (an OpenCode fleet
         agent, in particular) set its own run/session grouping explicitly,
         so ``GET /interactions?session_id=<run>`` reconstructs exactly
         that agent run across every turn and every routed engine
         (per-agent-run reconstruction, SPEC "Telemetry accuracy" #3).
         The value is correlation metadata and a compartment key inside the
         caller's own rows, never a credential; it must have the accepted
         shape (``routes/_session_bind.header_session_id``, LC-10a H-A4).
      2. The existing deterministic ``_compute_session_id(...)`` — BYTE-
         FOR-BYTE the prior behaviour when the header is absent, blank or
         malformed.
    """
    header = header_session_id(request)
    if header is not None:
        return header
    return _compute_session_id(source, first_user_content, user_id)


def _resolve_project(request: Request, payload: dict[str, Any]) -> str:
    """Resolve the project tag for this request (ADR-029).

    Precedence:
      1. ``X-Project`` HTTP header (case-insensitive — preferred).
      2. ``body.metadata.project`` — OpenAI-compatible metadata dict, if the
         client uses the standard field.
      3. ``body.project`` — legacy / direct JSON body field.
      4. ``"default"`` — unknown caller, still queryable.

    The header is trusted at face value (same honesty model as source
    detection). Per-project ACLs would add a JWT-claim cross-check; for
    now this is metadata for audit + recall_recent_sessions filtering.
    """
    header = request.headers.get("x-project")
    if isinstance(header, str) and header.strip():
        return header.strip()
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        meta_project = metadata.get("project")
        if isinstance(meta_project, str) and meta_project.strip():
            return meta_project.strip()
    body_project = payload.get("project")
    if isinstance(body_project, str) and body_project.strip():
        return body_project.strip()
    return "default"


_VALID_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _detect_source(request: Request) -> str:
    """Identify the calling client.

    Order of precedence (2026-05-16 — explicit-header path added):

    1. Explicit ``X-Source`` request header. Value lowercased then
       validated against ``[a-z0-9][a-z0-9_-]{0,31}``. Lets browser-
       side clients (audittrace-webui SPA, future LibreChat) self-
       identify cleanly instead of falling through UA detection
       (every browser UA is ``Mozilla/5.0 ...`` and would otherwise
       resolve to ``"unknown"``).
    2. ``User-Agent`` substring match for known terminal-side agents
       (opencode, continue, roocode, openai, curl, httpx).
    3. ``"unknown"`` fallback. This is what produces the ugly
       ``session_id`` prefix ``"unknown-..."`` — anything that hits
       it is a client we don't recognise.
    """
    raw = (request.headers.get("x-source") or "").strip().lower()
    if raw and _VALID_SOURCE_RE.match(raw):
        return raw
    ua = (request.headers.get("user-agent") or "").lower()
    for marker in ("opencode", "continue", "roocode", "openai", "curl", "httpx"):
        if marker in ua:
            return marker
    return "unknown"


def _resolve_thinking(request: Request) -> str | None:
    """Parse ``X-Thinking`` header (ADR-034).

    Returns ``"deep"`` or ``"fast"`` when explicitly set, or ``None``
    for ``auto`` (the default — don't touch ``chat_template_kwargs``).
    """
    raw = (request.headers.get("x-thinking") or "").strip().lower()
    if raw in ("deep", "fast"):
        return raw
    return None


def _apply_thinking_mode(payload: dict[str, Any], thinking: str | None) -> None:
    """Inject ``chat_template_kwargs.enable_thinking`` into *payload* in-place.

    ``deep``  → ``enable_thinking = True``
    ``fast``  → ``enable_thinking = False``
    ``None``  → leave payload untouched (auto / model default)
    """
    if thinking is None:
        return
    kwargs = payload.setdefault("chat_template_kwargs", {})
    kwargs["enable_thinking"] = thinking == "deep"


def _resolve_persist_mode(request: Request) -> str:
    """Parse ``X-Persist-Mode`` header (ADR-046).

    Returns ``"async"`` only on the explicit opt-in (case-insensitive
    ``async``). Every other value — absent, ``sync``, unknown — falls
    back to ``"sync"`` so a typo never silently drops persistence.
    The async branch is additionally gated by
    ``settings.async_persist_enabled`` at the call site.
    """
    raw = (request.headers.get("x-persist-mode") or "").strip().lower()
    return "async" if raw == "async" else "sync"


async def _iter_with_idle_timeout(
    resp: httpx.Response,
    chunk_timeout: float,
    keepalive_interval: float = 0,
) -> AsyncIterator[str | None]:
    """Wrap ``resp.aiter_lines()`` with per-chunk idle timeout + keep-alive (ADR-034).

    As long as SSE lines keep arriving within *chunk_timeout* seconds of
    each other, the stream stays alive indefinitely — even if the total
    duration far exceeds any flat timeout.

    When *keepalive_interval* > 0, yields ``None`` every
    *keepalive_interval* seconds during quiet periods (e.g. Qwen
    ``<think>``). The caller converts ``None`` to ``b": keep-alive\\n\\n"``
    (SSE comment frame). After *chunk_timeout* total silence, raises
    ``httpx.ReadTimeout``.

    When *keepalive_interval* is 0 (default), raises ``httpx.ReadTimeout``
    after *chunk_timeout* of silence — pure idle-timeout mode.
    """
    aiter = resp.aiter_lines().__aiter__()
    idle_elapsed = 0.0
    wait = keepalive_interval if keepalive_interval > 0 else chunk_timeout
    # We keep a single pending __anext__ task alive across keep-alive cycles
    # so cancellation doesn't corrupt the async generator's internal state.
    pending_next: asyncio.Task[str] | None = None
    try:
        while True:
            if pending_next is None:
                pending_next = asyncio.ensure_future(aiter.__anext__())
            done, _ = await asyncio.wait({pending_next}, timeout=wait)
            if done:
                try:
                    line = pending_next.result()
                except StopAsyncIteration:
                    return
                pending_next = None
                idle_elapsed = 0.0
                yield line
            else:
                # Timeout — no data arrived in this window.
                idle_elapsed += wait
                if keepalive_interval <= 0 or idle_elapsed >= chunk_timeout:
                    pending_next.cancel()
                    raise httpx.ReadTimeout(
                        f"No data received for {chunk_timeout}s"
                        " (per-chunk idle timeout)"
                    )
                yield None  # keep-alive signal
    finally:
        if pending_next is not None and not pending_next.done():
            pending_next.cancel()


async def _stream_upstream_with_keepalive_from_t0(
    client: httpx.AsyncClient,
    url: str,
    json_payload: dict[str, Any],
    keepalive_interval: float,
) -> AsyncIterator[bytes | httpx.Response]:
    """Race the upstream POST against an SSE keep-alive ticker from t=0.

    llama.cpp withholds HTTP response headers until the FIRST TOKEN — i.e.
    until prompt-eval completes. A bare
    ``async with client.stream(...) as resp:`` therefore blocks with ZERO
    bytes reaching the client from request-accept to first-token, and this
    module's existing keep-alive loop (``_iter_with_idle_timeout``) only
    starts once ``resp`` already exists — too late for a slow-first-token
    model (dense/long-context, prompt-eval exceeding the client's own
    body-read timeout), which disconnects before that loop ever runs.

    This generator keeps the client fed from t=0: it sends the request in
    the background (the same ``build_request`` + ``send(..., stream=True)``
    steps ``client.stream()`` performs internally — see
    ``httpx.AsyncClient.stream``) and races it against a
    *keepalive_interval*-second ticker, yielding ``b": keep-alive\\n\\n"``
    SSE comment frames on every tick that elapses before response headers
    arrive.

    The FINAL item yielded is always the resolved ``httpx.Response``.
    Callers MUST exhaust the generator to obtain it, and own closing the
    response themselves (e.g. ``contextlib.aclosing(resp)``) — this helper
    only owns the send race, not the response lifetime, so the existing
    ``_iter_with_idle_timeout`` body-read loop is unaffected.

    Fast path (spec sub-decision #4): when headers arrive before the first
    tick, NO keep-alive frame is yielded — behavior is byte-identical to a
    bare ``client.send``.
    """
    request = client.build_request("POST", url, json=json_payload)
    send_task: asyncio.Task[httpx.Response] = asyncio.ensure_future(
        client.send(request, stream=True)
    )
    try:
        while True:
            done, _ = await asyncio.wait({send_task}, timeout=keepalive_interval)
            if done:
                break
            yield b": keep-alive\n\n"
        yield send_task.result()
    except BaseException:
        if not send_task.done():
            send_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await send_task
        raise


def _shielded[**P, R](
    fn: Callable[P, Coroutine[Any, Any, R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Run ``fn`` inside a shielded anyio cancel scope.

    A client that leaves cancels the response task (anyio cancellation is level-
    triggered), and a cancelled commit would lose the audit row (ADR-029). The
    row is the evidence: the cancel is delivered after the write, never into it.
    """

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with anyio.CancelScope(shield=True):
            result = await fn(*args, **kwargs)
        return result

    return wrapper


@_shielded
async def _persist_interaction(
    project: str,
    source: str,
    question: str,
    answer: str,
    prompt_tokens: int,
    completion_tokens: int,
    session_id: str | None,
    model: str | None,
    user_id: str,
    *,
    status: str = "success",
    failure_class: str | None = None,
    error_detail: str | None = None,
    duration_ms: int | None = None,
    trace_id: str | None = None,
    input_media: str | None = None,
    client_message_id: str | None = None,
    event_class: str | None = None,
    output_media: str | None = None,
    web_search: str | None = None,
) -> int | None:
    """Persist a question/answer pair to PostgreSQL ``interactions``.

    Best-effort — failures are logged but never raised so a DB hiccup
    cannot break a chat response. Returns the autoincrement primary key
    of the new row (or ``None`` on failure) so the caller can use it as
    the FK for any downstream ``ToolCall`` rows linked to this interaction.

    DESIGN §15 Phase 2: ``user_id`` (Keycloak ``sub``) is persisted on
    every row so Phase 4 RLS policies and Phase 5 cross-user isolation
    tests can enforce per-user boundaries.

    ADR-025 Phase 4: return value is used by ``_flush_pending_tool_calls``
    to populate the ``tool_calls.interaction_id`` FK after the parent
    row lands.

    Migration 007 / ADR-033 seed: ``status`` defaults to ``"success"``;
    pass ``status="failed"`` with a ``failure_class`` when the upstream
    call timed out or errored so the failure is auditable alongside the
    successes.

    CONSOLE-AUDIT-EVIDENCE: ``client_message_id`` (migration 041) is the console message
    id. Explicit when the caller carries it (the async consumer, which has no request
    context); otherwise inherited from the request-scoped binding, so every persist
    path of a chat turn (success, failed, refused, timeout) records it. It is NOT part
    of the hashed field set below.

    IMAGES-AUDITED: ``event_class`` and ``output_media`` (migration 042) are written by
    ``routes/images.py`` only; every chat call site leaves both at ``None``, which hashes
    exactly as before (``event_class`` is in the 16-name tuple as ``null``;
    ``output_media`` is optional and absent when ``None``).

    B6 WEB-SEARCH-AUDITED: ``web_search`` (migration 043) is written by
    ``routes/web_search*.py`` only and, like ``output_media``, is hashed only when set.
    """
    try:
        if client_message_id is None:
            client_message_id = current_message_id()
        # Auto-capture trace_id from the active span when caller doesn't pass
        # one explicitly. Same value across all persist calls in a request
        # because the FastAPI server span stays active throughout, so this
        # works even when an inner @_lf_observe span has already closed
        # (tools mode). Caller can still pass an explicit value for deferred
        # persists where the span context isn't reliable.
        if trace_id is None:
            trace_id = _current_trace_id_hex()
        pg_factory = get_postgres_factory()
        session_factory = pg_factory.get_session_factory()
        async with session_factory() as db:
            from audittrace.integrity import content_hash as _content_hash

            # ADR-058 WS-A3: hash the exact persisted fields for tamper-
            # evidence. Hot-path-safe: pure function of this row's content,
            # no predecessor read and no lock (would serialise 500u writes).
            _fields = {
                "project": project,
                "source": source,
                "question": question,
                "answer": answer,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "timestamp": datetime.now().isoformat(),
                "session_id": session_id,
                "model": model,
                "user_id": user_id,
                "status": status,
                "failure_class": failure_class,
                "error_detail": error_detail,
                "duration_ms": duration_ms,
                "trace_id": trace_id,
                # Migration 040: part of the hashed content only when set.
                "input_media": input_media,
                # IMAGES-AUDITED: ``event_class`` is always hashed (``null`` for chat);
                # ``output_media`` (migration 042) only when set.
                "event_class": event_class,
                "output_media": output_media,
                # B6 (migration 043): only when set.
                "web_search": web_search,
            }
            record = InteractionRecord(
                **_fields,
                client_message_id=client_message_id,
                content_hash=_content_hash(_fields),
            )
            db.add(record)
            await db.commit()
            await db.refresh(record)
            logger.info(
                "interaction persisted id=%s user=%s status=%s project=%s model=%s duration_ms=%s",
                record.id,
                user_id,
                status,
                project,
                model,
                duration_ms,
            )
            return record.id
    except Exception as exc:  # pragma: no cover - defensive logging only
        logger.warning("Failed to persist interaction: %s", exc)
        return None


def _answer_from_state(state: _StreamState) -> str:
    """The answer text a streamed (inject-mode) turn has produced so far, tool
    calls rendered as text: what the success row stores at the end."""
    text_answer = "".join(state.chunks)
    if not state.tool_calls_acc:
        return text_answer
    tool_calls_text = _render_tool_calls_text(state.tool_calls_acc)
    return text_answer + "\n" + tool_calls_text if text_answer else tool_calls_text


async def _close_stream(stream_body: AsyncGenerator[bytes, None]) -> None:
    """Close a streamed response's generator once the request has ended.

    Run as the response's background task, so a client that left while the
    generator was parked at a ``yield`` still gets its disconnect row written
    now rather than whenever the garbage collector finds the generator. The
    generator was started in the response's stream task, so the ContextVar tokens
    its session / message-id bindings hold cannot be reset from this context
    (``ValueError``); those bindings end with that task's context regardless, so
    that one error is not a failure of the close. Anything else propagates.
    """
    with contextlib.suppress(ValueError):
        await stream_body.aclose()


async def _persist_client_disconnect(
    *,
    project: str,
    source: str,
    question: str,
    answer: str,
    prompt_tokens: int,
    completion_tokens: int,
    session_id: str | None,
    model: str,
    user_id: str,
    perf_start: float,
    trace_id: str | None,
    client_message_id: str | None,
    input_media: str | None,
) -> None:
    """Write the one row of a streamed turn whose client left before the end.

    ``answer`` is the content the client was sent; the token counts are what the
    upstream had reported by then (0 when it had reported none: the columns are
    NOT NULL, as on every other failed row). ``trace_id`` and
    ``client_message_id`` are passed in, captured when the stream began: the
    request context is not reliably bound where a cancelled generator is closed.
    The caller re-raises the cancellation; this never swallows it.
    """
    await _persist_interaction(
        project=project,
        source=source,
        question=question,
        answer=answer,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        session_id=session_id,
        model=model,
        user_id=user_id,
        status="failed",
        failure_class=FAILURE_CLIENT_DISCONNECTED,
        error_detail="client disconnected before the end of the stream",
        duration_ms=int((time.perf_counter() - perf_start) * 1000),
        trace_id=trace_id,
        input_media=input_media,
        client_message_id=client_message_id,
    )


async def _flush_pending_tool_calls(
    pending: list[PendingToolCall],
    interaction_id: int | None,
) -> None:
    """Write the accumulated ``ToolCall`` audit rows to Postgres.

    ADR-025 §Decision.5: every memory-tool invocation produces one row
    in the ``tool_calls`` table. The loop in ``_memory_tool_loop``
    accumulates ``PendingToolCall`` records during execution; this
    helper fills in the ``interaction_id`` FK and persists them after
    the parent ``InteractionRecord`` has landed.

    Best-effort semantics mirror ``_persist_interaction`` — a DB hiccup
    logs a warning instead of breaking the chat response. Partial
    success is acceptable: some rows land, some don't, rather than
    all-or-nothing rollback.
    """
    if not pending or interaction_id is None:
        return
    try:
        pg_factory = get_postgres_factory()
        session_factory = pg_factory.get_session_factory()
        async with session_factory() as db:
            for rec in pending:
                db.add(
                    ToolCall(
                        interaction_id=interaction_id,
                        user_id=rec.user_id,
                        agent_type=rec.agent_type,
                        tool_name=rec.tool_name,
                        args=rec.args,
                        result_summary=rec.result_summary,
                        error=rec.error,
                        started_at=rec.started_at,
                        duration_ms=rec.duration_ms,
                        granted_scope=rec.granted_scope,
                        # ADR-063 Phase 2 Track B (migration 021): None on
                        # every Phase 1 own-tool call — only
                        # ``services.mcp_broker`` ever sets these.
                        provenance=rec.provenance,
                        phase=rec.phase,
                        downstream_server=rec.downstream_server,
                        downstream_tool=rec.downstream_tool,
                        args_digest=rec.args_digest,
                        result_digest=rec.result_digest,
                        recall_matches=rec.recall_matches,
                        recall_matches_truncated=rec.recall_matches_truncated,
                    )
                )
            await db.commit()
            logger.info(
                "tool_calls persisted count=%d interaction_id=%s",
                len(pending),
                interaction_id,
            )
    except Exception as exc:  # pragma: no cover - defensive logging only
        logger.warning(
            "Failed to persist %d tool_calls for interaction %s: %s",
            len(pending),
            interaction_id,
            exc,
        )


async def _persist_or_enqueue(
    *,
    persist_mode: str,
    pending_tool_calls: list[PendingToolCall] | None = None,
    **kwargs: Any,
) -> int | None:
    """ADR-046 — branch sync vs async chat-completion persistence.

    When ``persist_mode == "async"`` AND ``settings.async_persist_enabled``,
    serialise ``kwargs`` (the ``_persist_interaction`` arguments) plus any
    ``pending_tool_calls`` and ``XADD`` to the persist stream. The consumer
    worker (``audittrace.services.async_persist.AsyncPersistConsumer``)
    drains the stream and calls ``_persist_interaction`` +
    ``_flush_pending_tool_calls`` itself; this returns ``None`` on the
    async branch.

    Otherwise (sync default, feature flag off, or ``XADD`` raised) run
    the sync path: ``_persist_interaction(**kwargs)`` and, if
    ``pending_tool_calls`` is non-empty, ``_flush_pending_tool_calls``.
    Returns the interaction id (or ``None`` on sync-side DB hiccup).

    Span attribute ``audittrace.persist.mode`` is set on every call so
    Grafana / Langfuse dashboards always have the dimension.
    """
    settings = get_settings()
    if persist_mode == "async" and settings.async_persist_enabled:
        from audittrace.services.async_persist import get_async_persist_producer

        # The consumer writes the row with no request context of its own: carry the
        # console message id in the payload explicitly (CONSOLE-AUDIT-EVIDENCE). Only
        # when there is one, so a turn without it enqueues the payload it always did
        # (an older consumer rejects the unknown key: drain the stream first on a
        # mixed-version rollout with async persistence on).
        message_id = current_message_id()
        if message_id is not None:
            kwargs.setdefault("client_message_id", message_id)

        try:
            producer = get_async_persist_producer()
            # Shielded like the sync write (``_shielded``): in async mode the enqueue
            # IS the audit row, and a client that leaves cancels this task.
            with anyio.CancelScope(shield=True):
                stream_id = await producer.enqueue(
                    kwargs=kwargs,
                    pending_tool_calls=pending_tool_calls,
                )
        except Exception:  # pragma: no cover - defensive
            stream_id = None
        if stream_id is not None:
            telemetry.set_current_span_attributes(
                {
                    "audittrace.persist.mode": "async",
                    "audittrace.persist.stream_id": stream_id,
                }
            )
            return None
        # Producer failed — fall through to sync to preserve the audit
        # invariant (feedback_traceability_requirement).

    interaction_id = await _persist_interaction(**kwargs)
    if pending_tool_calls:
        await _flush_pending_tool_calls(pending_tool_calls, interaction_id)
    telemetry.set_current_span_attributes({"audittrace.persist.mode": "sync"})
    return interaction_id


def _set_genai_request_attributes(
    payload: dict[str, Any],
    query: str,
    session_id: str,
    source: str,
    user_id: str,
    chat_upstream: str = "",
) -> None:
    """Tag the current span with gen_ai.* request attributes for Langfuse.

    DESIGN §15 Phase 2: ``langfuse.user.id`` now carries the Keycloak
    ``sub`` claim (the real identity) and ``sovereign.source`` keeps the
    agent string for observability.

    FLEET-ROUTE (SPEC invariant 6): ``chat_upstream`` — the resolved
    base upstream URL for this request (``resolve_chat_upstream``
    output) — is ADDITIVE: it surfaces which engine served the call
    (``audittrace.upstream.host``) alongside the existing
    ``gen_ai.request.model``, without displacing any pre-existing
    attribute. Empty string is tolerated (defaults to "" so callers
    that don't yet resolve an upstream keep working unchanged).
    """
    messages = payload.get("messages") or []
    telemetry.set_current_span_attributes(
        {
            "gen_ai.system": "llama.cpp",
            "gen_ai.request.model": payload.get("model", ""),
            "gen_ai.request.temperature": payload.get("temperature"),
            "gen_ai.request.top_p": payload.get("top_p"),
            "gen_ai.request.max_tokens": payload.get("max_tokens") or 0,
            "gen_ai.request.streaming": bool(payload.get("stream")),
            # Langfuse-native attributes
            "langfuse.session.id": session_id,
            "langfuse.user.id": user_id,
            "input.value": json.dumps(
                redact_media_payloads(messages, None), ensure_ascii=False
            )[:8000],
            "sovereign.memory.query": query,
            "sovereign.memory.project": payload.get("project") or "",
            "sovereign.source": source,
            "sovereign.user.id": user_id,
            # FLEET-ROUTE additive attribute (SPEC invariant 6).
            # upstream_host("") returns "" (no crash), so this is safe to
            # call unconditionally even for callers that pass no upstream.
            "audittrace.upstream.host": upstream_host(chat_upstream),
        }
    )


def _set_genai_response_attributes(response_json: dict[str, Any]) -> None:
    """Tag the current span with gen_ai.* response attributes from llama-server."""
    try:
        choices = response_json.get("choices") or []
        first = choices[0] if choices else {}
        message = first.get("message") or {}
        content = message.get("content") or ""
        finish_reason = first.get("finish_reason") or ""
        usage = response_json.get("usage") or {}
        telemetry.set_current_span_attributes(
            {
                "gen_ai.response.model": response_json.get("model", ""),
                "gen_ai.response.finish_reasons": finish_reason,
                "gen_ai.usage.input_tokens": usage.get("prompt_tokens", 0),
                "gen_ai.usage.output_tokens": usage.get("completion_tokens", 0),
                "output.value": content[:8000],
            }
        )
    except Exception:  # pragma: no cover
        pass


@log_call(logger=logger)
def _extract_query(payload: dict[str, Any]) -> str:
    """Extract the retrieval query from a raw chat request dict.

    Honours an explicit ``context_query`` field, otherwise falls back to the
    last user message. Tolerates OpenAI multi-part content arrays by joining
    their text parts. Only ``text`` parts that are objects are read: the schema allows
    ``content`` to be a string or a list of part objects, so any other element (a bare
    string, a number, a nested list) is not text here, as in ``media.redaction``.
    """
    cq = payload.get("context_query")
    if isinstance(cq, str) and cq:
        return cq
    for msg in reversed(payload.get("messages") or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                p.get("text", "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
    return ""


@log_call(logger=logger)
def _merge_system_message(
    messages: list[dict[str, Any]], memory_context: str
) -> list[dict[str, Any]]:
    """Merge memory context into the system message. Preserves all other fields.

    Crucially, every message is shallow-copied with ``dict(m)`` so fields like
    ``tool_call_id``, ``name``, ``tool_calls``, and ``function_call`` survive
    the augmentation. Pre-ADR-024 code stripped these.

    String content is concatenated. A list of content parts (OpenAI schema)
    gets the context as one leading ``text`` part; the caller's parts follow
    unchanged, so nothing is stringified or dropped.
    """
    result = [dict(m) for m in messages]
    for m in result:
        if m.get("role") == "system":
            original = m.get("content", "") or ""
            preamble = (
                memory_context
                + "\n\n---\n\n"
                + "**IMPORTANT: The memory context above contains ADRs, skills, "
                + "and semantic search results retrieved from the memory-server. "
                + "Answer questions from this context FIRST before using external "
                + "tools like bash, curl, or file reads. Only use tools when the "
                + "answer is not in the context above.**"
                + "\n\n---\n\n## Agent Instructions\n"
            )
            if isinstance(m.get("content"), list):
                m["content"] = [{"type": "text", "text": preamble}, *m["content"]]
            else:
                m["content"] = preamble + original
            return result
    # No system message — insert one at index 0
    result.insert(0, {"role": "system", "content": memory_context})
    return result


@_lf_observe(name="sovereign-chat-request")
async def _build_memory_context_with_trace(
    context_builder: ContextBuilderService,
    payload: dict[str, Any],
    query: str,
    session_id: str,
    source: str,
    user_context: UserContext,
    chat_upstream: str = "",
) -> tuple[str, str | None]:
    """Build memory context inside a Langfuse span; return (context, trace_id).

    Setting span attributes here works because the span IS active during this
    function's lifetime — unlike inside the streaming generator, which is
    consumed *after* the request handler has already returned its
    StreamingResponse object (at which point any context-manager span is
    closed). Capturing ``trace_id`` as a return value lets the post-stream
    code update the trace explicitly via the Langfuse ingestion API.

    DESIGN §15 Phase 2: ``user_context`` is threaded into the context
    builder so every layer can apply per-user scoping.

    FLEET-ROUTE: ``chat_upstream`` is the resolved upstream base URL for
    this request (passed by the caller, which has already computed it
    with ``resolve_chat_upstream`` — this function stays pure w.r.t.
    routing, it only tags the span with the result).
    """
    _set_genai_request_attributes(
        payload, query, session_id, source, user_context.user_id, chat_upstream
    )
    memory_context = await context_builder.build_system_context(
        user_context,
        project=payload.get("project"),
        query=query,
    )
    trace_id: str | None = None
    if _LANGFUSE_AVAILABLE:
        client = None
        try:
            client = _lf_get_client()
            if client is not None:
                trace_id = client.get_current_trace_id()
        except Exception:  # pragma: no cover
            trace_id = None
        if client is not None:
            try:
                client.update_current_span(
                    output={
                        "memory_context_chars": len(memory_context or ""),
                        "memory_context_preview": (memory_context or "")[:500],
                    }
                )
            except Exception:  # pragma: no cover - defensive
                pass
    return memory_context, trace_id


_LANGFUSE_INPUT_MESSAGE_CAP = 50


async def _record_langfuse_output(
    trace_id: str | None,
    answer: str,
    prompt_tokens: int,
    completion_tokens: int,
    finish_reason: str | None,
    tool_calls: list[dict[str, Any]] | None,
    session_id: str | None,
    model: str | None,
    user_id: str | None = None,
    input_messages: list[dict[str, Any]] | None = None,
) -> None:
    """Update a Langfuse trace with the LLM output via the ingestion API.

    Defensive — uses an explicit ``trace_id`` rather than relying on a span
    context manager being open. The streaming generator runs *after* the
    ``@observe`` span has already exited, so context-based updates would land
    on a closed observation and never appear in the UI.

    ``input_messages`` and ``user_id`` are the Phase-2 reconstructibility
    additions (EU AI Act Art. 12): without them, Langfuse renders the trace
    with Input/Output/User shown as "undefined" and the audit trail is
    illegible. Messages are truncated at 50 turns (``_LANGFUSE_INPUT_MESSAGE_CAP``)
    to keep payloads bounded.

    Async on purpose: a sync ``httpx.post`` here would block the event loop
    inside the streaming generator's tail and stall stream completion if
    Langfuse is slow. Both call sites are async so awaiting is free.
    """
    if not trace_id:
        return
    settings = get_settings()
    if not (
        settings.langfuse_host
        and settings.langfuse_public_key
        and settings.langfuse_secret_key
    ):
        return
    metadata: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "finish_reason": finish_reason or "unknown",
        "has_tool_calls": bool(tool_calls),
        "model_backend": model or "unknown",
    }
    if tool_calls:
        metadata["tool_calls"] = [
            {
                "name": (tc.get("function") or {}).get("name", ""),
                "id": tc.get("id", ""),
            }
            for tc in tool_calls
        ]
    body: dict[str, Any] = {
        "id": trace_id,
        "output": answer,
        "metadata": metadata,
    }
    if input_messages is not None:
        body["input"] = input_messages[:_LANGFUSE_INPUT_MESSAGE_CAP]
    if user_id:
        body["userId"] = user_id
    if session_id:
        body["sessionId"] = session_id
    # Every string leaf passes the ``scrub_text`` chokepoint (the same one spans and
    # log records pass), off the event loop: megabytes of regex must not run on it.
    body = await asyncio.to_thread(scrub_strings, body, scrub_text)
    try:
        ingestion_url = settings.langfuse_host.rstrip("/") + "/api/public/ingestion"
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post(
                ingestion_url,
                auth=(settings.langfuse_public_key, settings.langfuse_secret_key),
                json={
                    "batch": [
                        {
                            "id": f"output-{trace_id}",
                            "type": "trace-create",
                            "timestamp": datetime.now().isoformat() + "Z",
                            "body": body,
                        }
                    ]
                },
            )
    except Exception:  # pragma: no cover
        logger.debug("Langfuse ingestion update failed (non-fatal)", exc_info=True)


def _render_tool_calls_text(tool_calls_acc: dict[int, dict[str, Any]]) -> str:
    """Render accumulated tool_calls as ``[tool_call] name(args)`` lines."""
    lines: list[str] = []
    for idx in sorted(tool_calls_acc):
        tc = tool_calls_acc[idx]
        fn = tc.get("function") or {}
        args = fn.get("arguments") or ""
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        lines.append(f"[tool_call] {fn.get('name', '')}({args[:500]})")
    return "\n".join(lines)


# ──────────────── Tools-mode streaming (#299) ──────────────────────────────
#
# ``memory_mode=tools`` previously buffered the WHOLE agentic loop and
# emitted the answer in one SSE chunk at the very end (a now-removed
# synthesise-from-final-body path) — so OpenCode showed nothing for ~45 s
# then dumped everything at once. This streams every loop turn token-by-token
# instead: content deltas (including ``<think>``) are forwarded LIVE; internal
# memory tool_calls are swallowed + executed and the loop continues; an
# external tool_call or a no-tool answer terminates the loop. Single
# generation per turn — no double-generation, real time-to-first-token.


def _sse_content_frame(
    rid: str | None, created: int | None, model: str, content: str
) -> bytes:
    """One OpenAI ``chat.completion.chunk`` carrying a content delta.

    F32: the delta carries ``"role": "assistant"``. In tools mode no upstream
    chunk is passed through, so the client would otherwise never see a role and
    ``@langchain/openai`` builds a ``ChatMessageChunk`` (no tool_call_chunks, no
    usage). Every synthesised delta frame below carries it."""
    chunk = {
        "id": rid or "chatcmpl-sovereign",
        "object": "chat.completion.chunk",
        "created": created or 0,
        "model": model,
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}}],
    }
    return ("data: " + json.dumps(chunk) + "\n\n").encode()


def _sse_tool_calls_frame(
    rid: str | None, created: int | None, model: str, tool_calls: list[dict[str, Any]]
) -> bytes:
    """One chunk carrying the assembled external ``tool_calls`` delta so the
    agentic client (OpenCode) can execute them. Emitted whole (not fragmented)
    because the proxy already has the complete tool_calls block by the time it
    knows they are external.

    F32: OpenAI's chunk schema requires ``index`` on every ``delta.tool_calls``
    item; clients that merge chunks by index (LibreChat/LangChain agents) drop
    an index-less call. ``index`` is the item's list position (never trusted
    from the input) and the caller's list is not mutated."""
    indexed = [{**tc, "index": i} for i, tc in enumerate(tool_calls)]
    chunk = {
        "id": rid or "chatcmpl-sovereign",
        "object": "chat.completion.chunk",
        "created": created or 0,
        "model": model,
        "choices": [
            {"index": 0, "delta": {"role": "assistant", "tool_calls": indexed}}
        ],
    }
    return ("data: " + json.dumps(chunk) + "\n\n").encode()


def _sse_finish_frame(
    rid: str | None, created: int | None, model: str, finish_reason: str
) -> bytes:
    """Terminal chunk carrying ``finish_reason``; the delta holds only the
    F32 ``"role": "assistant"``."""
    chunk = {
        "id": rid or "chatcmpl-sovereign",
        "object": "chat.completion.chunk",
        "created": created or 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant"},
                "finish_reason": finish_reason,
            }
        ],
    }
    return ("data: " + json.dumps(chunk) + "\n\n").encode()


@dataclass
class _ToolsStreamResult:
    """Accumulator the tools-mode streaming loop fills so the caller can
    persist exactly what the user received (ADR-049 reconstructibility:
    the streamed answer IS the persisted answer — no separate generation)."""

    answer_text: str = ""
    # Content sent to the client during the turn in flight (it joins ``answer_text``
    # when the turn completes): what a client that leaves mid-turn was already sent.
    inflight_text: str = ""
    pending: list[PendingToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    finish_reason: str = "stop"
    external_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    resp_id: str | None = None
    created: int | None = None


def _assistant_msg_from_stream_state(state: _StreamState) -> dict[str, Any]:
    """Reconstruct the assistant message (content + tool_calls) from a
    streamed turn so it can be appended to the loop's conversation history,
    exactly as the buffered loop appends ``_extract_assistant_message``."""
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(state.chunks)}
    if state.tool_calls_acc:
        msg["tool_calls"] = [
            state.tool_calls_acc[i] for i in sorted(state.tool_calls_acc)
        ]
    return msg


async def _resolve_turn_buffered(
    client: httpx.AsyncClient,
    llama_url: str,
    turn_payload: dict[str, Any],
    messages: list[dict[str, Any]],
    user: UserContext,
    session_id: str,
    result: _ToolsStreamResult,
    tool_call_dialect: str | None = None,
    span: Span | None = None,
) -> tuple[list[bytes], bool]:
    """Resolve ONE turn via the buffered retry/no-tools fallback.

    Used only when streaming a turn hit the Qwen tool-args-malformed-JSON 500
    (``_is_tool_parse_error_500``). Reuses the proven
    ``_post_with_tool_parse_retry`` so the resilience is identical to the
    buffered loop. Returns ``(frames, terminal)``: ``frames`` are SSE bytes to
    forward (the fallback body is already fully generated, so its content is
    emitted as one frame), ``terminal`` says whether the loop should stop.
    """
    buffered_payload = dict(turn_payload)
    buffered_payload["stream"] = False
    resp = await _post_with_tool_parse_retry(client, llama_url, buffered_payload)
    body = resp.json()
    if tool_call_dialect:
        body = apply_to_body(
            body,
            dialect=tool_call_dialect,
            request=turn_payload,
            user=user,
            pending=result.pending,
            span=span,
        )
    rid = body.get("id")
    created = body.get("created")
    model = body.get("model") or ""
    if result.resp_id is None:
        result.resp_id = rid
    if result.created is None:
        result.created = created
    if model:
        result.model = model
    usage = body.get("usage") or {}
    result.prompt_tokens = usage.get("prompt_tokens", 0) or result.prompt_tokens
    result.completion_tokens += usage.get("completion_tokens", 0) or 0

    msg = (body.get("choices") or [{}])[0].get("message") or {}
    content = msg.get("content") or ""
    frames: list[bytes] = []
    if content:
        frames.append(_sse_content_frame(rid, created, model, content))
        result.answer_text += content

    tool_calls = _extract_tool_calls(body)
    if not tool_calls:
        result.finish_reason = (body.get("choices") or [{}])[0].get(
            "finish_reason"
        ) or "stop"
        return frames, True

    memory_calls, external_calls = _split_tool_calls_by_type(tool_calls)
    if external_calls:
        frames.append(_sse_tool_calls_frame(rid, created, model, tool_calls))
        result.external_tool_calls = tool_calls
        result.finish_reason = "tool_calls"
        tc_text = _render_tool_calls_text({i: tc for i, tc in enumerate(tool_calls)})
        result.answer_text = (
            result.answer_text + "\n" + tc_text if result.answer_text else tc_text
        )
        return frames, True

    # Memory-only turn: append assistant msg + execute, then keep looping.
    assistant_msg = _sanitise_assistant_tool_calls(_extract_assistant_message(body))
    messages.append(assistant_msg)
    for tc in memory_calls:
        await _execute_memory_tool(
            tc=tc,
            user_context=user,
            session_id=session_id,
            messages=messages,
            pending=result.pending,
        )
    return frames, False


_STREAM_GENERATION_SPAN = "llm.chat.completions"


def _tag_stream_generation(
    span: Span,
    user: UserContext,
    model: str,
    iteration: int,
    llama_url: str,
) -> None:
    """Mark *span* as a Langfuse generation for one streamed upstream turn (F41).

    Same contract as the non-streamed loop (``_memory_tool_loop``): additive
    telemetry only, no prompt/completion payload (the audit rows hold those).
    """
    span.set_attribute("langfuse.observation.type", "generation")
    span.set_attribute("openinference.span.kind", "LLM")
    span.set_attribute("gen_ai.request.model", model)
    span.set_attribute("langfuse.user.id", user.user_id)
    span.set_attribute("user.id", user.user_id)
    span.set_attribute("gen_ai.iteration", iteration)
    span.set_attribute("audittrace.upstream.host", upstream_host(llama_url))


def _record_stream_generation_usage(span: Span, turn: _StreamState) -> None:
    """Attach the turn's response model and token usage to its generation span.

    Langfuse reads ``gen_ai.usage.input_tokens`` / ``output_tokens`` as usage.
    Each count is written independently and only when the upstream reported it as a
    real int (bool excluded): absent or malformed (null, string, bool) is left absent --
    never a fabricated 0, and never an exception into the stream generator (the audit
    row and the SSE bytes must not depend on telemetry).
    """
    if turn.model:
        span.set_attribute("gen_ai.response.model", turn.model)
    for attr, reported, value in (
        ("gen_ai.usage.input_tokens", turn.prompt_reported, turn.prompt_tokens),
        (
            "gen_ai.usage.output_tokens",
            turn.completion_reported,
            turn.completion_tokens,
        ),
    ):
        if reported and type(value) is int:
            span.set_attribute(attr, value)


async def _stream_memory_tool_loop(
    *,
    llama_url: str,
    loop_payload: dict[str, Any],
    user: UserContext,
    session_id: str,
    settings: Settings,
    result: _ToolsStreamResult,
    upstream_api_key: SecretStr,
    tool_call_dialect: str | None = None,
) -> AsyncIterator[bytes]:
    """Stream the memory tool loop turn-by-turn (#299).

    Yields SSE byte frames to forward to the client and fills *result* for
    post-stream persistence. Each iteration streams one llama turn:

      * content deltas (``<think>`` + answer) → forwarded LIVE
      * memory tool_calls → swallowed, executed, loop continues
      * external tool_calls → forwarded so the client executes them, stop
      * no tool_calls → final answer (already streamed), stop

    httpx exceptions (timeout, connect, non-tool-parse status) propagate to
    the caller, which emits a structured SSE error frame and persists a
    failed-interaction audit row — same contract as the inject path.
    """
    messages = list(loop_payload.get("messages") or [])
    max_iterations = settings.memory_tool_loop_max_iterations
    chunk_timeout = settings.llama_chunk_timeout
    keepalive = settings.sse_keepalive_interval
    model_hint = loop_payload.get("model", "") or ""
    last_sigs: frozenset[tuple[str, str]] | None = None

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        limits=LLAMA_HTTPX_LIMITS,
        headers=llama_auth_headers(upstream_api_key),
    ) as client:
        for iteration in range(max_iterations):
            # F41: one Langfuse generation per upstream turn. ``start_span`` (not
            # ``start_as_current_span``): no ContextVar attach/detach across the
            # yields of this async generator; the span still ends on every exit
            # path (return, continue, upstream error, client disconnect).
            with _tracer.start_span(_STREAM_GENERATION_SPAN) as gen_span:
                _tag_stream_generation(gen_span, user, model_hint, iteration, llama_url)
                turn_payload = dict(loop_payload)
                turn_payload["messages"] = messages
                turn_payload["stream"] = True
                turn = _StreamState()
                native = (
                    NativeCallStreamFilter(tool_call_dialect)
                    if tool_call_dialect
                    else None
                )

                resp: httpx.Response | None = None
                async for item in _stream_upstream_with_keepalive_from_t0(
                    client, llama_url, turn_payload, keepalive
                ):
                    if isinstance(item, bytes):
                        yield item
                        continue
                    resp = item
                    break
                if resp is None:  # pragma: no cover - unreachable
                    raise RuntimeError(
                        "keep-alive race helper exhausted without an upstream response"
                    )
                async with contextlib.aclosing(resp):
                    if resp.status_code >= 400:
                        await resp.aread()
                        if _is_tool_parse_error_500(resp):
                            frames, terminal = await _resolve_turn_buffered(
                                client,
                                llama_url,
                                turn_payload,
                                messages,
                                user,
                                session_id,
                                result,
                                tool_call_dialect,
                                gen_span,
                            )
                            for f in frames:
                                yield f
                            if terminal:
                                return
                            continue
                        # Any other upstream error → let the caller shape the
                        # SSE error frame + failed audit row.
                        resp.raise_for_status()

                    check = StreamReplyCheck(resp)
                    async for line in _iter_with_idle_timeout(
                        resp, chunk_timeout, keepalive
                    ):
                        if line is None:
                            yield b": keep-alive\n\n"
                            continue
                        check.feed(line)
                        stripped = line.strip()
                        if not stripped.startswith("data: "):
                            continue
                        payload_str = stripped[6:]
                        if payload_str == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue
                        if native is not None:
                            # Before accumulation: the stored text and the
                            # history hold forwarded text only.
                            native.filter_chunk(chunk)
                        _accumulate_chunk(turn, chunk)
                        if result.resp_id is None and turn.id:
                            result.resp_id = turn.id
                        if result.created is None and turn.created:
                            result.created = turn.created
                        # Forward content deltas LIVE. tool_call fragments are
                        # held back — we don't yet know if they're memory
                        # (swallow) or external (forward at turn end).
                        choices = chunk.get("choices") or []
                        if choices:
                            piece = (choices[0].get("delta") or {}).get("content")
                            if piece:
                                result.inflight_text += piece
                                yield _sse_content_frame(
                                    turn.id or result.resp_id,
                                    turn.created or result.created,
                                    turn.model or model_hint,
                                    piece,
                                )
                    check.raise_unless_complete()
                _record_stream_generation_usage(gen_span, turn)
                if native is not None and tool_call_dialect:
                    end = finish_stream_turn(
                        native,
                        dialect=tool_call_dialect,
                        request=turn_payload,
                        structured=bool(turn.tool_calls_acc),
                        upstream_finish=turn.finish_reason,
                        user=user,
                        pending=result.pending,
                        span=gen_span,
                    )
                    if end.tool_calls:
                        turn.tool_calls_acc = dict(enumerate(end.tool_calls))
                    if end.finish_reason:
                        turn.finish_reason = end.finish_reason
                    if end.text:
                        turn.chunks.append(end.text)
                        result.inflight_text += end.text
                        yield _sse_content_frame(
                            turn.id or result.resp_id,
                            turn.created or result.created,
                            turn.model or model_hint,
                            end.text,
                        )

            # ── turn complete: accumulate usage + answer, decide disposition ──
            if turn.prompt_tokens:
                result.prompt_tokens = turn.prompt_tokens
            result.completion_tokens += turn.completion_tokens
            if turn.model:
                result.model = turn.model
            if turn.chunks:
                result.answer_text += "".join(turn.chunks)
            result.inflight_text = ""

            tool_calls = [turn.tool_calls_acc[i] for i in sorted(turn.tool_calls_acc)]
            if not tool_calls:
                # Final answer — content already streamed.
                result.finish_reason = turn.finish_reason or "stop"
                return

            memory_calls, external_calls = _split_tool_calls_by_type(tool_calls)
            if external_calls:
                result.external_tool_calls = tool_calls
                result.finish_reason = "tool_calls"
                yield _sse_tool_calls_frame(
                    result.resp_id,
                    result.created,
                    result.model or model_hint,
                    tool_calls,
                )
                tc_text = _render_tool_calls_text(
                    {i: tc for i, tc in enumerate(tool_calls)}
                )
                result.answer_text = (
                    result.answer_text + "\n" + tc_text
                    if result.answer_text
                    else tc_text
                )
                return

            # ADR-030 early exit: model repeating the same memory tool calls.
            this_sigs = _tool_call_signatures(memory_calls)
            if last_sigs is not None and this_sigs == last_sigs:
                logger.info(
                    "memory tool-call loop (stream) repeated signatures at "
                    "iteration %d — exiting early",
                    iteration + 1,
                )
                result.finish_reason = "stop"
                return
            last_sigs = this_sigs

            # Memory-only turn: append assistant msg + execute, then loop.
            assistant_msg = _sanitise_assistant_tool_calls(
                _assistant_msg_from_stream_state(turn)
            )
            messages.append(assistant_msg)
            for tc in memory_calls:
                await _execute_memory_tool(
                    tc=tc,
                    user_context=user,
                    session_id=session_id,
                    messages=messages,
                    pending=result.pending,
                )

        # Iteration cap — not an error; return whatever streamed so far.
        logger.warning(
            "memory tool-call loop (stream) reached max iterations (%d)",
            max_iterations,
        )
        result.finish_reason = "stop"


@router.get("/models")
@log_call(logger=logger)
async def list_models(
    model: str | None = None,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:query"]),
) -> Any:
    """Proxy GET /v1/models to llama-server.

    OpenAI-compatible clients (OpenCode, Continue) call this to discover
    available models before sending chat completions. FLEET-ROUTE: an
    optional ``?model=`` query param lets a caller ask which models a
    SPECIFIC routed engine serves (e.g. ``?model=mistral`` to list the
    Mistral upstream's models) — additive, defaults to the unrouted
    ``llama_url`` behaviour so existing callers are unaffected.
    """
    catalogued = await catalogue_check.models_listing()
    if catalogued is not None:
        return catalogued
    settings = get_settings()
    try:
        chat_route = resolve_chat_route(
            model or "",
            settings.model_routes,
            settings.llama_url,
            settings.llama_api_key,
        )
    except ModelRouteRefused as refused:
        # A listing is not an interaction: no audit row.
        return upstream_errors.gateway_error_response(
            501, refused.code, refused.message
        )
    models_url = chat_route.base_url.rstrip("/") + "/models"
    try:
        async with httpx.AsyncClient(
            timeout=10,
            limits=LLAMA_HTTPX_LIMITS,
            headers=llama_auth_headers(chat_route.api_key),
        ) as client:
            response = await client.get(models_url)
            return response.json()
    except httpx.ConnectError:
        return upstream_errors.gateway_error_response(
            502, FAILURE_UPSTREAM_UNREACHABLE, "llama-server unreachable"
        )
    except httpx.TimeoutException:
        return upstream_errors.gateway_error_response(
            504, FAILURE_PROXY_TIMEOUT, "llama-server timeout"
        )


@_lf_observe(name="sovereign-chat-request")
def _prepare_tools_mode_trace(
    payload: dict[str, Any],
    query: str,
    session_id: str,
    source: str,
    user_context: UserContext,
    chat_upstream: str = "",
) -> tuple[list[dict[str, Any]], str | None]:
    """Set gen_ai.* request attributes on the active Langfuse span and
    return ``(tools_for_user, trace_id)``.

    Mirrors the inject-mode helper ``_build_memory_context_with_trace`` so
    tools mode gets a real parent trace visible in the Langfuse UI. We
    must set the request attributes *inside* the decorated function so
    they land on the span the decorator just opened — writing them from
    the caller would land on whichever span is active there, or on none.

    ``tools_for_user`` is returned because computing it here is cheap and
    the caller needs it to build the ambient context and augment the
    outbound tools array. Keeping the computation on the same call avoids
    asking the registry twice.

    ``capture_output=False`` on the decorator stops Langfuse from
    auto-capturing this helper's return value (the tools list + trace_id
    tuple) as the span's ``output``. The authoritative output for the
    span is the LLM reply, which ``_record_langfuse_output`` pushes via
    the ingestion API *after* the tool-call loop completes. Without this
    flag the tools list clobbers the real answer in the Langfuse UI.

    FLEET-ROUTE: ``chat_upstream`` is the already-resolved upstream base
    URL (see ``_build_memory_context_with_trace`` docstring — same
    contract, this function stays pure w.r.t. routing).
    """
    _set_genai_request_attributes(
        payload, query, session_id, source, user_context.user_id, chat_upstream
    )
    tools_for_user = tools_visible_to(user_context)
    trace_id: str | None = None
    if _LANGFUSE_AVAILABLE:
        client = None
        try:
            client = _lf_get_client()
            if client is not None:
                trace_id = client.get_current_trace_id()
        except Exception:  # pragma: no cover
            trace_id = None
        # Best-effort span Output update — isolated in its own try so
        # a client-side API incompatibility never breaks trace_id
        # capture (which _record_langfuse_output depends on).
        if client is not None:
            try:
                client.update_current_span(
                    output={
                        "tools_advertised": [
                            (t.get("function") or {}).get("name", "?")
                            for t in tools_for_user
                        ],
                        "tool_count": len(tools_for_user),
                    }
                )
            except Exception:  # pragma: no cover - defensive
                pass
    return tools_for_user, trace_id


async def _handle_tools_mode(
    *,
    payload: dict[str, Any],
    user: UserContext,
    source: str,
    session_id: str,
    query: str,
    settings: Settings,
    chat_route: ResolvedChatRoute,
    persist_mode: str = "sync",
    input_media: str | None = None,
    safe_messages: list[Any],
) -> Any:
    """ADR-025 ``memory_mode=tools`` path.

    1. Build the minimal ambient context (identity + project + date +
       tool hints) and merge it into the request's system message.
    2. Augment the ``tools`` array with the memory tools the caller is
       scoped for, alongside whatever tools the client already sent.
    3. Run the proxy-internal tool-call loop (non-streaming round-trips
       to llama-server until the model answers, a mixed/external tool
       call appears, or the iteration cap is hit).
    4. Persist the ``InteractionRecord`` and flush accumulated
       ``PendingToolCall`` audit rows linked to its id.
    5. Push the LLM output to Langfuse via the ingestion API using the
       ``trace_id`` captured from the ``@_lf_observe`` helper span.
    6. Return the final body as JSON, or synthesise an SSE stream from
       it when the caller asked for ``stream=true``.

    Per-tool-call child spans are intentionally not emitted here — that
    richer instrumentation is a Phase 5 follow-up for ADR-025. The parent
    chat observation with input/output + usage is enough to restore
    parity with inject mode in the Langfuse UI.
    """
    project = payload["project"]  # ADR-029: set by _resolve_project on entry
    requested_model = payload.get("model", "")
    is_stream = bool(payload.get("stream"))

    # FLEET-ROUTE: the entry point resolved the route (PER-ROUTE UPSTREAM KEY).
    # Only the URL reaches the traced helper below, never the route or its key.
    resolved_upstream = chat_route.base_url

    # 1 — Open the parent Langfuse span, capture trace_id, and compute
    # which memory tools the caller is scoped for. Runs in a worker
    # thread so the synchronous @_lf_observe decorator doesn't block the
    # event loop (same pattern as inject mode's context build).
    tools_for_user, trace_id = await asyncio.to_thread(
        _prepare_tools_mode_trace,
        payload,
        query,
        session_id,
        source,
        user,
        resolved_upstream,
    )

    ambient = build_ambient_context(user, project, tools_for_user)

    existing_tools = payload.get("tools") or []
    augmented_tools = list(existing_tools) + tools_for_user

    augmented_messages = _merge_system_message(payload["messages"], ambient)
    loop_payload = dict(payload)
    loop_payload["messages"] = augmented_messages
    loop_payload["tools"] = augmented_tools
    loop_payload["stream"] = False  # loop is always non-streaming internally

    llama_url = resolved_upstream.rstrip("/") + "/chat/completions"
    # One resolve per request; ``None`` keeps both loops as they were.
    tool_call_dialect = tool_call_dialect_for(requested_model)

    # ───────────────────── Streaming branch (#299) ──────────────────────
    # Stream the agentic loop turn-by-turn so content (including <think>)
    # reaches the client as it is generated, instead of the old
    # buffer-everything-then-one-chunk behaviour. Persistence + Langfuse
    # capture happen after the stream drains, recording exactly what the
    # user received (single generation — no double-gen, ADR-049).
    if is_stream:

        async def _iter_tools_stream_and_capture() -> AsyncGenerator[bytes, None]:
            result = _ToolsStreamResult()
            stream_perf_start = time.perf_counter()
            started_trace_id = _current_trace_id_hex()
            started_message_id = current_message_id()
            try:
                async for frame in _stream_memory_tool_loop(
                    llama_url=llama_url,
                    loop_payload=loop_payload,
                    user=user,
                    session_id=session_id,
                    settings=settings,
                    result=result,
                    upstream_api_key=chat_route.api_key,
                    tool_call_dialect=tool_call_dialect,
                ):
                    yield frame
                # M3 slice 1 (spec §4.4): a deterministic, orchestrator-
                # emitted sources trailer — flag-gated, default off, so
                # this is a no-op for every existing streaming consumer.
                # Only on a genuine final answer (``finish_reason=="stop"``)
                # — an externally-forwarded tool_calls turn has no answer
                # yet to cite sources for. Built from ``result.pending``,
                # the SAME records flushed to the ``tool_calls`` audit
                # table below — never a second, potentially divergent,
                # read path, and never model-generated.
                if (
                    settings.response_sources == "trailer"
                    and result.finish_reason == "stop"
                ):
                    trailer = build_sources_trailer(result.pending)
                    if trailer is not None:
                        yield _sse_content_frame(
                            result.resp_id,
                            result.created,
                            result.model or requested_model,
                            trailer,
                        )
                # Trailing frames: finish + synthetic usage + DONE. Held until the
                # audit row is written (ADR-029): a client that leaves after the
                # last content frame must not take the success row with it.
                usage_state = _StreamState()
                usage_state.id = result.resp_id
                usage_state.created = result.created
                usage_state.model = result.model
                usage_state.prompt_tokens = result.prompt_tokens
                usage_state.completion_tokens = result.completion_tokens
                trailing_frames = [
                    _sse_finish_frame(
                        result.resp_id,
                        result.created,
                        result.model or requested_model,
                        result.finish_reason,
                    ),
                    _build_synthetic_usage_chunk(usage_state, requested_model),
                    b"data: [DONE]\n\n",
                ]
            except (asyncio.CancelledError, GeneratorExit):
                # The client left mid-stream (Starlette cancels the response task,
                # then closes this generator): record the turn, then ALWAYS
                # re-raise. No swallow: the task must still end cancelled.
                await _persist_client_disconnect(
                    project=project,
                    source=source,
                    question=query,
                    answer=result.answer_text + result.inflight_text,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    perf_start=stream_perf_start,
                    trace_id=started_trace_id,
                    client_message_id=started_message_id,
                    input_media=input_media,
                )
                raise
            except httpx.TimeoutException as exc:
                frame = _emit_sse_error_frame(
                    FAILURE_PROXY_TIMEOUT,
                    f"llama-server idle timeout after {settings.llama_chunk_timeout}s",
                    504,
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_PROXY_TIMEOUT,
                    error_detail=str(exc)[:500],
                    duration_ms=int((time.perf_counter() - stream_perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return
            except httpx.ConnectError as exc:
                frame = _emit_sse_error_frame(
                    FAILURE_UPSTREAM_UNREACHABLE,
                    "llama-server unreachable",
                    502,
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_UPSTREAM_UNREACHABLE,
                    error_detail=str(exc)[:500],
                    duration_ms=int((time.perf_counter() - stream_perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return
            except httpx.HTTPStatusError as exc:
                hit = upstream_errors.classify_status_error(exc, loop_payload)
                frame = upstream_errors.frame_or(
                    hit,
                    _emit_sse_error_frame(
                        FAILURE_UPSTREAM_ERROR,
                        f"llama-server returned status {exc.response.status_code}",
                        502,
                    ),
                )
                interaction_id = await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_UPSTREAM_ERROR,
                    error_detail=upstream_errors.stream_detail(hit, exc),
                    duration_ms=int((time.perf_counter() - stream_perf_start) * 1000),
                    input_media=input_media,
                )
                await _flush_pending_tool_calls(result.pending, interaction_id)
                yield frame
                return
            except Exception as exc:
                logger.exception("tools-mode streaming generator failed unexpectedly")
                frame = _emit_sse_error_frame(
                    FAILURE_INTERNAL_ERROR,
                    "Internal error during streaming.",
                    500,
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_INTERNAL_ERROR,
                    error_detail=str(exc)[:500],
                    duration_ms=int((time.perf_counter() - stream_perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return

            # Success persistence — record exactly the streamed answer.
            # Gate #5 (request-model fidelity): the interactions row records
            # the CLIENT-REQUESTED alias — the value FLEET-ROUTE routed on —
            # NEVER the upstream's echoed ``result.model`` (llama.cpp echoes
            # the full GGUF path). The resolved engine is asserted on the
            # linked trace span (``audittrace.upstream.host``), not here
            # (Option A, operator decision 2026-08-06 — no schema change).
            await _persist_or_enqueue(
                persist_mode=persist_mode,
                pending_tool_calls=result.pending,
                project=project,
                source=source,
                question=query,
                answer=result.answer_text,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                session_id=session_id,
                model=requested_model,
                user_id=user.user_id,
                duration_ms=int((time.perf_counter() - stream_perf_start) * 1000),
                input_media=input_media,
            )
            for trailing_frame in trailing_frames:
                yield trailing_frame
            await _record_langfuse_output(
                trace_id=trace_id,
                answer=result.answer_text,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                finish_reason=result.finish_reason,
                tool_calls=result.external_tool_calls or None,
                session_id=session_id,
                model=requested_model,
                user_id=user.user_id,
                input_messages=safe_messages,
            )

        stream_body = stream_with_bound_session(
            session_id,
            stream_with_bound_message_id(
                current_message_id(), _iter_tools_stream_and_capture()
            ),
        )
        return StreamingResponse(
            stream_body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            # A client that leaves while the generator is parked at a ``yield``
            # leaves it open until the garbage collector finds it; closing it here
            # makes the disconnect row land when the request ends, not at some GC.
            background=BackgroundTask(_close_stream, stream_body),
        )

    # 2 — Run the loop. On TimeoutException or unexpected Exception we
    # persist a failed-interaction audit row BEFORE propagating, so a
    # request that times out mid-loop still has a forensic DB trail.
    # ``pending`` is caller-owned and passed into the loop, so it survives a
    # raise. An upstream STATUS error flushes it onto the failed interaction
    # row (non_stream_upstream_error); the timeout, connect and internal
    # arms below still drop it (AT-FAILED-TURN-TOOLCALLS-NON-STATUS-ARMS).
    perf_start = time.perf_counter()
    pending: list[PendingToolCall] = []
    try:
        final_body, pending = await run_memory_tool_loop(
            llama_url=llama_url,
            payload=loop_payload,
            user_context=user,
            session_id=session_id,
            max_iterations=settings.memory_tool_loop_max_iterations,
            timeout_seconds=settings.llama_chunk_timeout,
            llama_api_key=chat_route.api_key,
            pending=pending,
            tool_call_dialect=tool_call_dialect,
        )
    except httpx.TimeoutException as exc:
        await _persist_interaction(
            project=project,
            source=source,
            question=query,
            answer="",
            prompt_tokens=0,
            completion_tokens=0,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            status="failed",
            failure_class=FAILURE_PROXY_TIMEOUT,
            error_detail=str(exc)[:500],
            duration_ms=int((time.perf_counter() - perf_start) * 1000),
            input_media=input_media,
        )
        return upstream_errors.gateway_error_response(
            504,
            FAILURE_PROXY_TIMEOUT,
            f"llama-server timeout after {settings.llama_chunk_timeout}s",
        )
    except httpx.HTTPStatusError as exc:
        return await upstream_errors.non_stream_upstream_error(
            exc,
            loop_payload,
            pending,
            project=project,
            source=source,
            question=query,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            perf_start=perf_start,
            input_media=input_media,
        )
    except httpx.ConnectError as exc:
        await _persist_interaction(
            project=project,
            source=source,
            question=query,
            answer="",
            prompt_tokens=0,
            completion_tokens=0,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            status="failed",
            failure_class=FAILURE_UPSTREAM_UNREACHABLE,
            error_detail=str(exc)[:500],
            duration_ms=int((time.perf_counter() - perf_start) * 1000),
            input_media=input_media,
        )
        return upstream_errors.gateway_error_response(
            502, FAILURE_UPSTREAM_UNREACHABLE, "llama-server unreachable"
        )
    except Exception as exc:
        await _persist_interaction(
            project=project,
            source=source,
            question=query,
            answer="",
            prompt_tokens=0,
            completion_tokens=0,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            status="failed",
            failure_class=FAILURE_INTERNAL_ERROR,
            error_detail=str(exc)[:500],
            duration_ms=int((time.perf_counter() - perf_start) * 1000),
            input_media=input_media,
        )
        raise  # let the FastAPI global handler shape the 500

    # 3 — Extract answer text + usage for the interaction row
    choices = final_body.get("choices") or []
    first = choices[0] if choices else {}
    message = first.get("message") or {}
    answer_text = message.get("content") or ""
    final_tool_calls = message.get("tool_calls") or []
    if final_tool_calls:
        tc_acc = {i: tc for i, tc in enumerate(final_tool_calls)}
        answer_text = (
            answer_text + "\n" + _render_tool_calls_text(tc_acc)
            if answer_text
            else _render_tool_calls_text(tc_acc)
        )
    usage = final_body.get("usage") or {}
    finish_reason = first.get("finish_reason") or "stop"
    # Gate #5 (request-model fidelity): the interactions row + Langfuse
    # generation record the CLIENT-REQUESTED alias unconditionally — NEVER
    # ``final_body["model"]`` (llama.cpp's echoed GGUF path). The resolved
    # engine is asserted on the linked trace span, not a row column
    # (Option A, operator decision 2026-08-06 — no schema change).

    # 4 — Persist interaction + flush audit rows. ADR-046: async branch
    # XADDs to audittrace:persist:stream when the caller opts in via
    # X-Persist-Mode: async (and the feature flag is on); the consumer
    # worker drains and flushes tool_calls itself. Sync default is
    # bit-identical to the pre-ADR-046 behaviour.
    await _persist_or_enqueue(
        persist_mode=persist_mode,
        pending_tool_calls=pending,
        project=project,
        source=source,
        question=query,
        answer=answer_text,
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        session_id=session_id,
        model=requested_model,
        user_id=user.user_id,
        duration_ms=int((time.perf_counter() - perf_start) * 1000),
        input_media=input_media,
    )

    # 5 — Push the output to Langfuse. Best-effort: the helper swallows
    # its own exceptions so a Langfuse outage cannot break the chat
    # response. No-op when ``trace_id`` is None (Langfuse disabled).
    await _record_langfuse_output(
        trace_id=trace_id,
        answer=answer_text,
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        finish_reason=finish_reason,
        tool_calls=final_tool_calls or None,
        session_id=session_id,
        model=requested_model,
        user_id=user.user_id,
        input_messages=safe_messages,
    )

    # Tag the currently-active span (the FastAPI root observation) with
    # the answer so the Langfuse observation-detail panel stops
    # rendering "undefined" when the auditor clicks the root span.
    try:
        telemetry.set_current_span_attributes(
            {
                "langfuse.observation.output": str(answer_text)[:4000],
            }
        )
    except Exception:  # pragma: no cover - defensive attribute write
        pass

    # 6 — M3 slice 1 (spec §4.4): append the deterministic sources trailer
    # to the CLIENT-FACING body only — never to ``answer_text`` above, which
    # is what got persisted + pushed to Langfuse. The trailer is a
    # rendering of already-audited data (the ``tool_calls`` rows just
    # flushed), not new audit data, so it stays out of the audit-record
    # answer field. Flag-gated, default off (byte-identical for every
    # existing consumer); only on a genuine final answer, mirroring the
    # streaming branch's ``finish_reason == "stop"`` guard.
    if settings.response_sources == "trailer" and finish_reason == "stop":
        trailer = build_sources_trailer(pending)
        if trailer is not None:
            body_choices = final_body.get("choices") or []
            if body_choices:
                body_message = body_choices[0].get("message") or {}
                body_message["content"] = (body_message.get("content") or "") + trailer
                body_choices[0]["message"] = body_message

    # 7 — Return the final body as JSON. The streaming case returned far
    # earlier via the per-turn streaming branch (#299); by here the request
    # is always non-streaming.
    return final_body


@router.post("/chat/completions")
async def chat_completions(
    http_request: Request,
    context_builder: ContextBuilderService = Depends(get_context_builder),
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:query"]),
    user: UserContext = Depends(require_user),
) -> Any:
    """OpenAI-compatible chat completions with memory augmentation.

    Raw dict pass-through proxy: every field on the inbound request is
    forwarded to llama-server unchanged except ``messages``, which has the
    memory context merged into its system entry. This preserves
    ``tools``, ``tool_choice``, ``tool_calls``, ``tool_call_id``, ``name``,
    ``response_format``, ``parallel_tool_calls``, and any future OpenAI-spec
    field without code changes (ADR-024).

    No ``@log_call`` decorator on purpose — the streaming generator is
    consumed *after* this function returns, so a context-manager span here
    would close before the generator ran. The explicit ``@observe`` on
    ``_build_memory_context_with_trace`` owns the request span instead.
    """
    # SESSION-ID-BIND (v1.31.0 WP-6): the implementation binds the resolved
    # ``session_id`` into the request scope opened here, so it is restored
    # when the response object is returned; the streaming branches re-bind
    # inside their body generator (``_session_bind.stream_with_bound_session``).
    # (A comment, not docstring text: the docstring is the OpenAPI description.)
    with contextlib.ExitStack() as request_scope:
        return await _chat_completions_impl(
            http_request, context_builder, user, request_scope
        )


async def _chat_completions_impl(
    http_request: Request,
    context_builder: ContextBuilderService,
    user: UserContext,
    request_scope: contextlib.ExitStack,
) -> Any:
    """The body of :func:`chat_completions` (see its docstring)."""
    settings = get_settings()
    reset_langgraph_step()  # backlog #02: per-trace step counter
    try:
        payload: dict[str, Any] = await http_request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid JSON body: {exc}"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
        raise HTTPException(status_code=422, detail="messages: list required")

    # LIBRECHAT-IMAGE-SLICE: digest every image part ONCE, off the event loop (decode
    # + sha256 of megabytes is CPU work; /health shares the loop). Telemetry below is
    # given the redacted copy; the model server gets the original, byte for byte.
    media = await asyncio.to_thread(digest_input_media, payload["messages"])
    input_media = media.to_json() if media is not None else None
    safe_messages = redact_media_payloads(payload["messages"], media)

    # Tag the ACTIVE FastAPI root span with Langfuse-native input so the
    # observation detail panel shows the caller's messages instead of
    # rendering "undefined". The trace-level input/output set via the
    # ingestion API (commit e7005e0) populates the list-view card; this
    # span-level tag populates the click-into observation panel. Both
    # points need data for the UI to look consistent.
    try:
        telemetry.set_current_span_attributes(
            {
                "langfuse.observation.input": json.dumps(
                    safe_messages[-10:], ensure_ascii=False
                )[:4000],
                "user.id": user.user_id,
                "langfuse.user.id": user.user_id,
            }
        )
        if media is not None:
            telemetry.set_current_span_attributes(media.span_attributes())
    except Exception:  # pragma: no cover - defensive attribute write
        pass

    # ADR-029: tag every interaction with the caller's project. Precedence:
    # X-Project header → body.metadata.project → body.project → "default".
    # Header wins so an agent can carry one provider config per project and
    # drop the tag in cleanly via a single HTTP header.
    payload["project"] = _resolve_project(http_request, payload)

    # ADR-034: depth is a user-expressed knob. Parse X-Thinking header
    # and inject chat_template_kwargs.enable_thinking into the payload
    # BEFORE branching into inject/tools so both paths honour it.
    thinking = _resolve_thinking(http_request)
    _apply_thinking_mode(payload, thinking)

    query = _extract_query(payload)
    source = _detect_source(http_request)
    first_user = next(
        (
            m.get("content", "")
            for m in payload["messages"]
            if isinstance(m, dict)
            and m.get("role") == "user"
            and isinstance(m.get("content"), str)
        ),
        query or "",
    )
    session_id = _resolve_session_id(http_request, source, first_user, user.user_id)
    # SESSION-ID-BIND: every log line below carries ``session_id``; restored
    # when ``chat_completions`` exits ``request_scope`` (AC-6.3).
    request_scope.enter_context(bound_session_id(session_id))
    # CONSOLE-AUDIT-EVIDENCE: the console message id, read once and bound for every
    # persist below (``_persist_interaction`` reads it); the streaming branches re-bind
    # inside their body generator. Never hashed, never a 4xx.
    client_message_id = header_message_id(http_request)
    request_scope.enter_context(bound_message_id(client_message_id))

    # An image the audit cannot name, or a media link the model host would fetch,
    # is refused BEFORE the mode and stream branches: one branch for every refusal.
    refusal = classify_refusal(payload["messages"], media)
    if refusal is not None:
        return await upstream_errors.refused_request_response(
            refusal,
            project=payload["project"],
            source=source,
            question=query,
            session_id=session_id,
            model=str(payload.get("model", "")),
            user_id=user.user_id,
            input_media=input_media,
        )

    # MODEL CATALOGUE: the one model decision, after the media refusal (which wins)
    # and before any route is resolved.
    not_offered = await catalogue_check.check_chat_model(
        payload,
        project=payload["project"],
        source=source,
        question=query,
        session_id=session_id,
        user_id=user.user_id,
        input_media=input_media,
    )
    if not_offered is not None:
        return not_offered

    # PER-ROUTE UPSTREAM KEY: ONE resolution for both modes, here, so that a route
    # that is off or has no key is refused in the same audited branch, before any
    # upstream client is built and before any stream opens.
    try:
        chat_route = resolve_chat_route(
            str(payload.get("model") or ""),
            settings.model_routes,
            settings.llama_url,
            settings.llama_api_key,
        )
    except ModelRouteRefused as refused:
        return await upstream_errors.route_refused_response(
            refused,
            project=payload["project"],
            source=source,
            question=query,
            session_id=session_id,
            model=str(payload.get("model", "")),
            user_id=user.user_id,
            input_media=input_media,
        )

    # ADR-025 Phase 4: branch on memory_mode. The inject path (default)
    # runs the pre-Phase-4 4-layer context build; the tools path runs
    # the proxy-internal tool-call loop.
    persist_mode = _resolve_persist_mode(http_request)

    if settings.memory_mode == "tools":
        return await _handle_tools_mode(
            payload=payload,
            user=user,
            source=source,
            session_id=session_id,
            query=query,
            settings=settings,
            chat_route=chat_route,
            persist_mode=persist_mode,
            input_media=input_media,
            safe_messages=safe_messages,
        )

    # FLEET-ROUTE: the resolved host is tagged on the trace span (SPEC
    # invariant 6). Only the URL reaches the traced helper, never the key.
    requested_model = payload.get("model", "")
    resolved_upstream = chat_route.base_url

    # Build memory context inside an @observe span (off-loop because the
    # context builder hits ChromaDB and disk synchronously) and capture an
    # explicit trace_id for the post-stream Langfuse update.
    memory_context, trace_id = await _build_memory_context_with_trace(
        context_builder,
        payload,
        query,
        session_id,
        source,
        user,
        resolved_upstream,
    )

    # Augment messages list — every other message field is preserved verbatim.
    augmented_messages = _merge_system_message(payload["messages"], memory_context)
    proxy_payload = dict(payload)  # shallow copy of top-level keys
    proxy_payload["messages"] = augmented_messages

    llama_url = resolved_upstream.rstrip("/") + "/chat/completions"
    project = payload["project"]  # ADR-029: set by _resolve_project on entry
    is_stream = bool(payload.get("stream"))

    # ─────────────────────────── Streaming branch ───────────────────────────
    if is_stream:

        async def _iter_and_capture() -> AsyncGenerator[bytes, None]:
            state = _StreamState()
            perf_start = time.perf_counter()
            started_trace_id = _current_trace_id_hex()
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        connect=10.0, read=None, write=30.0, pool=10.0
                    ),
                    limits=LLAMA_HTTPX_LIMITS,
                    headers=llama_auth_headers(chat_route.api_key),
                ) as client:
                    resp: httpx.Response | None = None
                    async for item in _stream_upstream_with_keepalive_from_t0(
                        client,
                        llama_url,
                        proxy_payload,
                        settings.sse_keepalive_interval,
                    ):
                        if isinstance(item, bytes):
                            yield item
                            continue
                        resp = item
                        break
                    if resp is None:  # pragma: no cover - unreachable
                        raise RuntimeError(
                            "keep-alive race helper exhausted without an"
                            " upstream response"
                        )
                    async with contextlib.aclosing(resp):
                        await upstream_errors.read_error_body(resp)
                        resp.raise_for_status()
                        check = StreamReplyCheck(resp)
                        async for line in _iter_with_idle_timeout(
                            resp,
                            settings.llama_chunk_timeout,
                            settings.sse_keepalive_interval,
                        ):
                            if line is None:
                                # ADR-034: SSE comment frame — invisible to
                                # JSON parsers, holds connection through proxies.
                                yield b": keep-alive\n\n"
                                continue
                            check.feed(line)
                            stripped = line.strip()
                            if not stripped.startswith("data: "):
                                # Forward blank/non-data lines verbatim (SSE separators)
                                yield (line + "\n").encode()
                                continue
                            payload_str = stripped[6:]
                            if payload_str == "[DONE]":
                                # Hold the marker — synthetic usage chunk goes first.
                                state.done_seen = True
                                continue
                            # Accumulate BEFORE the frame leaves: what a client that
                            # leaves right after it was sent is always in ``state``.
                            try:
                                chunk = json.loads(payload_str)
                            except json.JSONDecodeError:
                                yield (line + "\n").encode()
                                continue
                            _accumulate_chunk(state, chunk)
                            yield (line + "\n").encode()
                        check.raise_unless_complete()
                # Synthetic usage chunk for OpenAI clients that need it, then
                # DONE: held until the audit row is written (ADR-029), so a
                # client that leaves after the last content frame cannot take
                # the success row with it.
                trailing_frames = [_build_synthetic_usage_chunk(state, requested_model)]
                if state.done_seen:
                    trailing_frames.append(b"data: [DONE]\n\n")
            except (asyncio.CancelledError, GeneratorExit):
                # The client left mid-stream: record the turn, then ALWAYS re-raise.
                await _persist_client_disconnect(
                    project=project,
                    source=source,
                    question=query,
                    answer=_answer_from_state(state),
                    prompt_tokens=state.prompt_tokens,
                    completion_tokens=state.completion_tokens,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    perf_start=perf_start,
                    trace_id=started_trace_id,
                    client_message_id=client_message_id,
                    input_media=input_media,
                )
                raise
            except httpx.TimeoutException as exc:
                # Proxy timeout — the Qwen <think> loop took longer than
                # AUDITTRACE_LLAMA_PROXY_TIMEOUT. Emit a structured SSE
                # error frame so clients (OpenCode, curl) see the shape
                # of the failure, persist a failed-interaction audit
                # row, and let the stream close cleanly. See migration
                # 007 and the 2026-04-16 plan in
                # ~/.claude/plans/reflective-discovering-platypus.md.
                frame = _emit_sse_error_frame(
                    FAILURE_PROXY_TIMEOUT,
                    f"llama-server idle timeout after {settings.llama_chunk_timeout}s",
                    504,
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_PROXY_TIMEOUT,
                    error_detail=str(exc)[:500],
                    duration_ms=int((time.perf_counter() - perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return
            except httpx.ConnectError as exc:
                frame = _emit_sse_error_frame(
                    FAILURE_UPSTREAM_UNREACHABLE,
                    "llama-server unreachable",
                    502,
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_UPSTREAM_UNREACHABLE,
                    error_detail=str(exc)[:500],
                    duration_ms=int((time.perf_counter() - perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return
            except httpx.HTTPStatusError as exc:
                hit = upstream_errors.classify_status_error(exc, proxy_payload)
                frame = upstream_errors.frame_or(
                    hit,
                    _emit_sse_error_frame(
                        FAILURE_UPSTREAM_ERROR,
                        f"llama-server returned status {exc.response.status_code}",
                        502,
                    ),
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_UPSTREAM_ERROR,
                    error_detail=upstream_errors.stream_detail(hit, exc),
                    duration_ms=int((time.perf_counter() - perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return
            except Exception as exc:
                logger.exception("streaming chat generator failed unexpectedly")
                frame = _emit_sse_error_frame(
                    FAILURE_INTERNAL_ERROR,
                    "Internal error during streaming.",
                    500,
                )
                await _persist_interaction(
                    project=project,
                    source=source,
                    question=query,
                    answer="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    session_id=session_id,
                    model=requested_model,
                    user_id=user.user_id,
                    status="failed",
                    failure_class=FAILURE_INTERNAL_ERROR,
                    error_detail=str(exc)[:500],
                    duration_ms=int((time.perf_counter() - perf_start) * 1000),
                    input_media=input_media,
                )
                yield frame
                return

            # Post-stream: build answer including tool_calls if present
            answer = _answer_from_state(state)

            # ADR-046: success-path persistence honours X-Persist-Mode.
            # Gate #5 (request-model fidelity): record the CLIENT-REQUESTED
            # alias unconditionally — never ``state.model`` (llama.cpp's
            # echoed GGUF path). Resolved engine lives on the trace span
            # (Option A, operator decision 2026-08-06).
            await _persist_or_enqueue(
                persist_mode=persist_mode,
                project=project,
                source=source,
                question=query,
                answer=answer,
                prompt_tokens=state.prompt_tokens,
                completion_tokens=state.completion_tokens,
                session_id=session_id,
                model=requested_model,
                user_id=user.user_id,
                duration_ms=int((time.perf_counter() - perf_start) * 1000),
                input_media=input_media,
            )
            for trailing_frame in trailing_frames:
                yield trailing_frame
            await _record_langfuse_output(
                trace_id=trace_id,
                answer=answer,
                prompt_tokens=state.prompt_tokens,
                completion_tokens=state.completion_tokens,
                finish_reason=state.finish_reason,
                tool_calls=(
                    [state.tool_calls_acc[i] for i in sorted(state.tool_calls_acc)]
                    if state.tool_calls_acc
                    else None
                ),
                session_id=session_id,
                model=requested_model,
                user_id=user.user_id,
                input_messages=safe_messages,
            )

        stream_body = stream_with_bound_session(
            session_id,
            stream_with_bound_message_id(client_message_id, _iter_and_capture()),
        )
        return StreamingResponse(
            stream_body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            # See the tools-mode response: close the generator when the request
            # ends, so a disconnect row never waits for the garbage collector.
            background=BackgroundTask(_close_stream, stream_body),
        )

    # ──────────────────────── Non-streaming branch ──────────────────────────
    ns_perf_start = time.perf_counter()
    try:
        # Wrap in a Langfuse-recognised generation span (parity with the
        # tools-mode path in _memory_tool_loop.py). Nests inside the
        # HTTPXClientInstrumentor span so Tempo's peer.service edge to
        # qwen-chat-llm is preserved.
        with _tracer.start_as_current_span("llm.chat.completions") as gen_span:
            gen_span.set_attribute("langfuse.observation.type", "generation")
            gen_span.set_attribute("openinference.span.kind", "LLM")
            gen_span.set_attribute(
                "gen_ai.request.model", proxy_payload.get("model", "")
            )
            gen_span.set_attribute("langfuse.user.id", user.user_id)
            gen_span.set_attribute("user.id", user.user_id)
            gen_span.set_attribute("audittrace.memory_mode", "inject")
            # FLEET-ROUTE (SPEC invariant 6) — additive; which engine
            # actually served this generation.
            gen_span.set_attribute("audittrace.upstream.host", upstream_host(llama_url))
            try:
                gen_span.set_attribute(
                    "input.value",
                    json.dumps(
                        {
                            "messages": redact_media_payloads(
                                proxy_payload.get("messages", [])[-10:], None
                            )
                        },
                        ensure_ascii=False,
                    )[:4000],
                )
            except Exception:  # pragma: no cover - defensive serialisation
                pass
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(
                    connect=10.0,
                    read=settings.llama_chunk_timeout,
                    write=30.0,
                    pool=10.0,
                ),
                limits=LLAMA_HTTPX_LIMITS,
                headers=llama_auth_headers(chat_route.api_key),
            ) as client:
                response = await client.post(llama_url, json=proxy_payload)
            body = upstream_errors.completion_or_raise(response, proxy_payload)
            try:
                usage = body.get("usage", {}) or {}
                gen_span.set_attribute(
                    "gen_ai.usage.prompt_tokens",
                    int(usage.get("prompt_tokens") or 0),
                )
                gen_span.set_attribute(
                    "gen_ai.usage.completion_tokens",
                    int(usage.get("completion_tokens") or 0),
                )
                choice_msg = (body.get("choices") or [{}])[0].get("message") or {}
                completion = choice_msg.get("content") or ""
                if completion:
                    gen_span.set_attribute(
                        "gen_ai.response.completion", str(completion)[:4000]
                    )
                    gen_span.set_attribute("output.value", str(completion)[:4000])
            except Exception:  # pragma: no cover - defensive serialisation
                pass
    except httpx.ConnectError as exc:
        await _persist_interaction(
            project=project,
            source=source,
            question=query,
            answer="",
            prompt_tokens=0,
            completion_tokens=0,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            status="failed",
            failure_class=FAILURE_UPSTREAM_UNREACHABLE,
            error_detail=str(exc)[:500],
            duration_ms=int((time.perf_counter() - ns_perf_start) * 1000),
            input_media=input_media,
        )
        return upstream_errors.gateway_error_response(
            502, FAILURE_UPSTREAM_UNREACHABLE, "llama-server unreachable"
        )
    except httpx.TimeoutException as exc:
        await _persist_interaction(
            project=project,
            source=source,
            question=query,
            answer="",
            prompt_tokens=0,
            completion_tokens=0,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            status="failed",
            failure_class=FAILURE_PROXY_TIMEOUT,
            error_detail=str(exc)[:500],
            duration_ms=int((time.perf_counter() - ns_perf_start) * 1000),
            input_media=input_media,
        )
        return upstream_errors.gateway_error_response(
            504,
            FAILURE_PROXY_TIMEOUT,
            f"llama-server timeout after {settings.llama_chunk_timeout}s",
        )
    except httpx.HTTPStatusError as exc:
        return await upstream_errors.non_stream_upstream_error(
            exc,
            proxy_payload,
            [],
            project=project,
            source=source,
            question=query,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            perf_start=ns_perf_start,
            input_media=input_media,
        )

    _set_genai_response_attributes(body)
    try:
        choices = body.get("choices") or []
        message_obj = (choices[0].get("message") or {}) if choices else {}
        answer = message_obj.get("content") or ""
        ns_tool_calls = message_obj.get("tool_calls") or []
        if ns_tool_calls:
            # Reuse the same renderer as the streaming branch by indexing into
            # the same shape (function/{name,arguments}).
            tc_acc = {i: tc for i, tc in enumerate(ns_tool_calls)}
            tool_text = _render_tool_calls_text(tc_acc)
            answer = (answer + "\n" + tool_text) if answer else tool_text
        usage = body.get("usage") or {}
        if not isinstance(usage, dict):
            logger.warning(
                "upstream usage is not a JSON object (type=%s); stored as absent",
                type(usage).__name__,
            )
            usage = {}
        finish_reason = (choices[0].get("finish_reason") if choices else None) or "stop"
        # ADR-046: success-path persistence honours X-Persist-Mode.
        # Gate #5 (request-model fidelity): record the CLIENT-REQUESTED
        # alias unconditionally — never ``body["model"]`` (llama.cpp's
        # echoed GGUF path). Resolved engine lives on the trace span
        # (``audittrace.upstream.host``, Option A, operator decision
        # 2026-08-06 — no schema change).
        await _persist_or_enqueue(
            persist_mode=persist_mode,
            project=project,
            source=source,
            question=query,
            answer=answer,
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            duration_ms=int((time.perf_counter() - ns_perf_start) * 1000),
            input_media=input_media,
        )
        await _record_langfuse_output(
            trace_id=trace_id,
            answer=answer,
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            finish_reason=finish_reason,
            tool_calls=ns_tool_calls or None,
            session_id=session_id,
            model=requested_model,
            user_id=user.user_id,
            input_messages=safe_messages,
        )
        # Tag the root observation with the answer so clicking it in
        # Langfuse shows real content instead of "undefined" (parity
        # with the tools-mode branch above).
        try:
            telemetry.set_current_span_attributes(
                {"langfuse.observation.output": str(answer)[:4000]}
            )
        except Exception:  # pragma: no cover - defensive attribute write
            pass
    except Exception:  # pragma: no cover - capture is best-effort
        logger.exception("post-response capture failed")
    return body
