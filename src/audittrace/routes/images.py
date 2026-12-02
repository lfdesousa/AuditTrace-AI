"""``POST /v1/images/generations``: an audited, OpenAI-compatible image route (IMAGES-AUDITED).

A client that asks an image provider directly leaves the audit trail. This route puts the
call back inside it: ONE ``interactions`` row per call (success, refusal, upstream error)
with ``event_class="image_gen"``, one ``images.generate`` span and one metric increment.
The generated image is recorded by its SHA-256, MIME type (from the magic bytes) and decoded
size in ``output_media`` (migration 042), never by its bytes; the response body is the
upstream body, byte for byte.

Flow: bind the console ids -> read the body -> resolve the upstream (501 when the model has
none) -> validate (400) -> call the upstream through the shared client (bounded, trace
headers suppressed) -> digest the body OFF the event loop -> persist -> answer. Any
``ImagesError`` on the way becomes an OpenAI-shaped error AND a ``status="failed"`` row.
An image is relayed only when its success row was stored: ``_persist_interaction`` is
best-effort and answers ``None`` for a refused write, which this route treats as a failure.
A call leaves exactly one row on a healthy database, by two rules. Every caller string a
row stores is bounded up front (the project tag, see ``images_request.over_long_project``).
The failed row is written in TWO steps: first with the bounded caller text the success row
would have held (the project, the prompt capped at ``images_max_prompt_chars``, the model cut
at 128, the shape-checked session id, source and console message id), so a refusal records
what was asked and for which project (spec 4.3); only when the database REFUSES that write
(``RowNotStoredError``) is a FALLBACK row written that stores no caller text at all: project
``default``, empty question, answer and model, source ``unknown``, a session id computed from
the user alone, no console message id, and a fixed detail. Where caller text is itself the
reason for the refusal (an over-long project, a body that cannot be stored, an over-long
prompt) the call goes straight to the fallback form. The one exception to "exactly one row"
is a database that refuses every write: no image is relayed, and each refused attempt is
logged at ERROR with identifiers only.
``chat.py`` is reused, not changed: ``_persist_interaction`` for the row,
``_openai_error_body`` for the envelope.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request, Security
from fastapi.responses import JSONResponse, Response

from audittrace import telemetry
from audittrace.auth import require_user, validate_jwt
from audittrace.config import Settings, get_settings
from audittrace.identity import UserContext
from audittrace.routes._message_id_bind import bound_message_id, header_message_id
from audittrace.routes._session_bind import header_session_id
from audittrace.routes.chat import (
    _compute_session_id,
    _detect_source,
    _openai_error_body,
    _persist_interaction,
    _resolve_project,
    _resolve_session_id,
)
from audittrace.routes.memory_scan import EVENT_CLASS_IMAGE_GEN
from audittrace.services.console_store._context import bound_session_id
from audittrace.services.images import request as images_request
from audittrace.services.images import upstream
from audittrace.services.images.errors import FAILURE_CLASSES, ImagesError
from audittrace.services.images.metric import record_generation
from audittrace.services.images.response_digest import ResponseDigest, digest_response
from audittrace.services.images.route import (
    ResolvedRoute,
    resolve_route,
    route_label,
)

logger = logging.getLogger(__name__)

router = APIRouter()

#: The longest model text recorded on a row or a span.
_MODEL_CHARS = 128


def get_images_client(request: Request) -> httpx.AsyncClient:
    """The shared, keep-alive client the lifespan builds (and closes) for image upstreams.

    Absent only when the app was started without its lifespan: a startup-ordering bug,
    never a request-time condition to paper over.
    """
    client: httpx.AsyncClient | None = getattr(request.app.state, "images_client", None)
    if client is None:
        raise RuntimeError(
            "images client not initialised: the app lifespan has not run"
        )
    return client


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _output_media(digest: ResponseDigest, host: str) -> str:
    """The canonical JSON stored in ``interactions.output_media`` (ADDENDUM-1 B.1)."""
    return _canonical(
        {
            "images": [image.as_record() for image in digest.images],
            "upstream_host": host,
        }
    )


def _error_response(error: ImagesError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status,
        content=_openai_error_body(
            error.message,
            error.failure_class,
            type_=(
                "not_supported"
                if error.status == 501
                else "invalid_request_error"
                if error.status == 400
                else "api_error"
            ),
            param=error.param,
            status=error.status,
        ),
    )


class RowNotStoredError(Exception):
    """The row writer was answered "not stored" (``_persist_interaction`` is best-effort and
    reports a failed write as ``None``). For the image route that is a failure of the call:
    an image is never relayed unless its success row exists."""


#: What the fallback row carries in place of caller text.
_FALLBACK_PROJECT = "default"
_FALLBACK_SOURCE = "unknown"
#: The detail of a fallback row written after the first failed row was refused: fixed, so it
#: cannot echo the text the database refused. The failure class column names the reason.
_FALLBACK_DETAIL = (
    "the first failed row was refused by the database; stored without caller text"
)


async def _store_row(
    *,
    project: str,
    source: str,
    user: UserContext,
    model: str,
    session_id: str | None,
    started: float,
    question: str,
    answer: str,
    prompt_tokens: int,
    completion_tokens: int,
    failure_class: str | None,
    error_detail: str | None,
    output_media: str | None,
) -> None:
    """The ONE place that calls the row writer. A failure class outside the closed set is a
    programming error and is refused before anything is written. A write the database
    did not accept is logged at ERROR with the call's identifiers (never caller text) and
    raised as :class:`RowNotStoredError`."""
    if failure_class is not None and failure_class not in FAILURE_CLASSES:
        raise ValueError(f"unknown images failure_class: {failure_class!r}")
    stored = await _persist_interaction(
        project,
        source,
        question,
        answer,
        prompt_tokens,
        completion_tokens,
        session_id,
        model[:_MODEL_CHARS],
        user.user_id,
        status="failed" if failure_class else "success",
        failure_class=failure_class,
        error_detail=error_detail,
        duration_ms=int((time.perf_counter() - started) * 1000),
        event_class=EVENT_CLASS_IMAGE_GEN,
        output_media=output_media,
    )
    if stored is None:
        logger.error(
            "image audit row not stored: user=%s session=%s status=%s failure_class=%s",
            user.user_id,
            session_id,
            "failed" if failure_class else "success",
            failure_class,
        )
        raise RowNotStoredError(failure_class or "success")


async def _write_success_row(
    *,
    request: Request,
    user: UserContext,
    payload: dict[str, Any],
    model: str,
    session_id: str | None,
    started: float,
    question: str,
    digest: ResponseDigest,
    host: str,
) -> None:
    """The success row: the only row that stores caller text (the prompt, capped, and the
    project tag, bounded up front by ``images_request.over_long_project``)."""
    await _store_row(
        project=_resolve_project(request, payload),
        source=_detect_source(request),
        user=user,
        model=model,
        session_id=session_id,
        started=started,
        question=question,
        answer=digest.revised_prompt,
        prompt_tokens=digest.prompt_tokens,
        completion_tokens=digest.completion_tokens,
        failure_class=None,
        error_detail=None,
        output_media=_output_media(digest, host),
    )


async def _write_failed_row(
    *,
    request: Request,
    user: UserContext,
    payload: dict[str, Any],
    model: str,
    question: str,
    session_id: str | None,
    started: float,
    error: ImagesError,
) -> None:
    """Step 1 of the failed row: the bounded caller text, as the success row would hold it
    (project, capped prompt, model cut at 128, the shape-checked session id, source and
    console message id) and the error's detail. Raises :class:`RowNotStoredError` when the
    database refuses it."""
    await _store_row(
        project=_resolve_project(request, payload),
        source=_detect_source(request),
        user=user,
        model=model,
        session_id=session_id,
        started=started,
        question=question,
        answer="",
        prompt_tokens=0,
        completion_tokens=0,
        failure_class=error.failure_class,
        error_detail=error.error_detail,
        output_media=None,
    )


async def _write_fallback_row(
    *,
    user: UserContext,
    started: float,
    error: ImagesError,
    detail: str | None,
) -> None:
    """Step 2: a row that stores NO caller text, so a value the database refused on the
    earlier rows cannot refuse it. It takes no request, payload, prompt or model: project
    ``default``, source ``unknown``, empty question, answer and model, a session id computed
    from the user alone, and no console message id (the binding is cleared for the write)."""
    with bound_message_id(None):
        await _store_row(
            project=_FALLBACK_PROJECT,
            source=_FALLBACK_SOURCE,
            user=user,
            model="",
            session_id=_compute_session_id(_FALLBACK_SOURCE, "", user.user_id),
            started=started,
            question="",
            answer="",
            prompt_tokens=0,
            completion_tokens=0,
            failure_class=error.failure_class,
            error_detail=detail,
            output_media=None,
        )


async def _write_failed_rows(
    *,
    request: Request,
    user: UserContext,
    payload: Any,
    model: str,
    question: str,
    session_id: str | None,
    started: float,
    error: ImagesError,
    caller_text_ok: bool,
) -> None:
    """One failed row per call, in two steps. With ``caller_text_ok`` the first attempt keeps
    the bounded caller text; it is skipped when caller text is itself the reason for the
    refusal. The fallback row is written only when no earlier row was stored. When the
    database refuses the fallback too, it is already logged at ERROR and the caller still
    gets the mapped error, never the image."""
    detail = error.error_detail
    if caller_text_ok:
        try:
            await _write_failed_row(
                request=request,
                user=user,
                payload=payload if isinstance(payload, dict) else {},
                model=model,
                question=question,
                session_id=session_id,
                started=started,
                error=error,
            )
            return
        except RowNotStoredError:
            detail = _FALLBACK_DETAIL
    with contextlib.suppress(RowNotStoredError):
        await _write_fallback_row(
            user=user, started=started, error=error, detail=detail
        )


def _span_attributes(
    user: UserContext,
    model: str,
    route: ResolvedRoute | None,
    digest: ResponseDigest | None,
    failure_class: str | None,
) -> dict[str, Any]:
    """Names only: never the prompt, the base64, a key or a header value."""
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "image_generation",
        "gen_ai.request.model": model[:_MODEL_CHARS],
        "user.id": user.user_id,
        "langfuse.user.id": user.user_id,
    }
    if route is not None:
        attributes["server.address"] = route.host
    if digest is not None:
        attributes["audittrace.images.count"] = len(digest.images)
        attributes["audittrace.images.bytes_total"] = sum(i.size for i in digest.images)
    if failure_class is not None:
        attributes["audittrace.images.failure_class"] = failure_class
    return attributes


@router.post("/images/generations", response_model=None)
async def generate_images(
    request: Request,
    client: httpx.AsyncClient = Depends(get_images_client),
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:query"]),
    user: UserContext = Depends(require_user),
) -> Response:
    """Generate an image through the configured upstream; one audit row per call.

    The body and the answer are OpenAI-shaped. The audit row names each image by hash,
    type and size and never holds the image. ``X-AuditTrace-Message-Id`` and
    ``X-Session-Id`` tie the row to the console turn that asked for it.
    """
    with contextlib.ExitStack() as scope:
        scope.enter_context(bound_message_id(header_message_id(request)))
        return await _generate(request, client, user, scope)


async def _generate(
    request: Request,
    client: httpx.AsyncClient,
    user: UserContext,
    scope: contextlib.ExitStack,
) -> Response:
    settings = get_settings()
    started = time.perf_counter()
    payload: Any = None
    model = ""
    route: ResolvedRoute | None = None
    digest: ResponseDigest | None = None
    question = ""
    session_id: str | None = header_session_id(request)
    failure_class: str | None = None
    caller_text_ok = False
    with telemetry.start_span("images.generate"):
        try:
            unreadable: ImagesError | None = None
            try:
                payload = await request.json()
            except Exception:  # noqa: BLE001 - any parse failure (RecursionError too) is a 400
                unreadable = images_request.unreadable_body()
            if unreadable is None and not images_request.encodable(payload):
                # Valid JSON whose text cannot be stored or forwarded (a lone surrogate):
                # drop it before ANY step reads a caller string (hash, model, prompt).
                payload = None
                unreadable = images_request.unencodable_body()
            if unreadable is None:
                # A project tag the index of ``interactions.project`` cannot hold: refused
                # before the upstream is called, so no image is generated and billed.
                unreadable = images_request.over_long_project(
                    request.headers.get("x-project"), payload
                )
            # Caller text may sit on the first failed row only when it is not itself the
            # reason for the refusal (fail closed: False until proven, so any earlier
            # exception goes straight to the fallback row).
            caller_text_ok = unreadable is None and not images_request.prompt_over_cap(
                payload, settings
            )
            model = images_request.model_of(payload)
            question = images_request.question_of(payload, settings)
            session_id = _resolve_session_id(
                request, _detect_source(request), question, user.user_id
            )
            scope.enter_context(bound_session_id(session_id))
            if unreadable is not None:
                raise unreadable
            route = resolve_route(model, settings)
            images_request.validate(payload, settings)
            body = await upstream.generate(
                client,
                route,
                images_request.upstream_body(payload, settings, user.user_id),
                timeout_s=settings.images_upstream_timeout_s,
                max_bytes=settings.images_max_response_bytes,
            )
            digest = await asyncio.to_thread(digest_response, body)
            await _write_success_row(
                request=request,
                user=user,
                payload=payload,
                model=model,
                session_id=session_id,
                started=started,
                question=question,
                digest=digest,
                host=route.host,
            )
        except Exception as exc:  # noqa: BLE001 - the route-level last resort, see _as_images_error
            error = _as_images_error(exc)
            failure_class = error.failure_class
            await _write_failed_rows(
                request=request,
                user=user,
                payload=payload,
                model=model,
                question=question,
                session_id=session_id,
                started=started,
                error=error,
                caller_text_ok=caller_text_ok,
            )
            telemetry.set_current_span_attributes(
                _span_attributes(user, model, route, None, failure_class)
            )
            record_generation(_label(model, settings, route), failure_class)
            return _error_response(error)
        telemetry.set_current_span_attributes(
            _span_attributes(user, model, route, digest, None)
        )
    record_generation(route.label, "success")
    return Response(content=body, media_type="application/json")


def _as_images_error(exc: Exception) -> ImagesError:
    """The classified error for ``exc``: itself when it is an ``ImagesError``, else the LAST
    RESORT, so no exception can leave a call without its one failed row.

    The last resort uses an existing closed code (``images_upstream_error``, 502), a fixed
    message, and stores only the exception TYPE name, never its text (which can echo caller
    input). The image, if any, is not relayed.
    """
    if isinstance(exc, ImagesError):
        return exc
    logger.exception("image route: unclassified failure", exc_info=exc)
    return ImagesError(
        "images_upstream_error",
        502,
        "The image gateway failed to complete this request. Try again in a moment.",
        error_detail=f"unclassified failure: {type(exc).__name__}",
    )


def _label(model: str, settings: Settings, route: ResolvedRoute | None) -> str:
    return route.label if route is not None else route_label(model, settings)


__all__ = ["generate_images", "get_images_client", "router"]
