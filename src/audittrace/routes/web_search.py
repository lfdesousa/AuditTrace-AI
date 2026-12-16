"""``POST /v1/web/search``: web search through the audit trail (B6 WEB-SEARCH-AUDITED).

A search the console runs itself leaves the audit trail. This route puts it back inside:
ONE ``interactions`` row per call (``event_class`` ``web_search``; success, refusal and
failure alike), one ``web_search.query`` span plus one ``web_search.fetch`` span per page,
and one metric increment per stage. The row holds the query, every result, every page read
named by its SHA-256 (never the page) and the read policy that applied; its ``answer`` is
the exact text the model is given.

Flow: bind the console ids -> read and validate the body (400) -> resolve the provider (501)
-> the per-user limiter (429 / 503) -> the provider call -> the read policy -> the pages ->
the untrusted-data envelope -> persist -> answer. No answer without a stored row. Any
``WebSearchError`` on the way becomes an OpenAI-shaped error AND a ``failed`` row; a page
that is refused or fails is NOT a failed call. Nothing of the caller, the session or the
trace leaves with a provider call or a page fetch, and no log line or span attribute holds
the query or a URL (they are in the audit row, under row-level security).
"""

from __future__ import annotations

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
from audittrace.config import get_settings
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
from audittrace.routes.memory_scan import EVENT_CLASS_WEB_SEARCH
from audittrace.services.console_store._context import bound_session_id
from audittrace.services.web_search import (
    engine_selection,
    envelope,
    metric,
    pages,
    policy,
    rate_limit,
    remote_page_fetcher,
    request_validation,
    selection,
)
from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.fetch_limits import FetchLimits
from audittrace.services.web_search.local_page_fetcher import LocalPageFetcher
from audittrace.services.web_search.page_source import PageFetcher
from audittrace.services.web_search.read_policy import ReadPolicy
from audittrace.services.web_search.search_result import SearchResult

logger = logging.getLogger(__name__)

router = APIRouter()

CONTRACT = "audittrace.web_search.v1"
_RECORD_VERSION = 1
_PROJECT_MAX_CHARS = 255
_FALLBACK_PROJECT = "default"
_FALLBACK_SOURCE = "unknown"
_FALLBACK_DETAIL = (
    "the first failed row was refused by the database; stored without caller text"
)


class RowNotStoredError(Exception):
    """The row writer answered "not stored": for this route a failure of the call, because
    nothing of a search is returned unless its row exists."""


def get_web_search_client(request: Request) -> httpx.AsyncClient:
    """The shared, keep-alive client the lifespan builds (and closes) for the provider.

    Absent only when the app was started without its lifespan: a startup-ordering bug,
    never a request-time condition to paper over.
    """
    client: httpx.AsyncClient | None = getattr(
        request.app.state, "web_search_client", None
    )
    if client is None:
        raise RuntimeError(
            "web search client not initialised: the app lifespan has not run"
        )
    return client


def get_page_fetcher(
    request: Request, client: httpx.AsyncClient = Depends(get_web_search_client)
) -> PageFetcher:
    """The page fetcher, built on first use and kept for the life of the app: remote when
    ``web_search_fetcher_url`` is set (the chart always sets it), else in process."""
    state = request.app.state
    fetcher: PageFetcher | None = getattr(state, "web_search_page_fetcher", None)
    if fetcher is None:
        settings = get_settings()
        limits = FetchLimits.from_settings(settings)
        fetcher = (
            remote_page_fetcher.RemotePageFetcher(
                remote_page_fetcher.build_client(), limits
            )
            if settings.web_search_fetcher_url
            else LocalPageFetcher(client, limits)
        )
        state.web_search_page_fetcher = fetcher
    return fetcher


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _error_response(error: WebSearchError) -> JSONResponse:
    headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
    return JSONResponse(
        status_code=error.status,
        headers=headers,
        content=_openai_error_body(
            error.message,
            error.failure_class,
            type_=(
                "not_supported"
                if error.status == 501
                else "invalid_request_error"
                if error.status == 400
                else "rate_limit_error"
                if error.status == 429
                else "api_error"
            ),
            param=error.param,
            status=error.status,
        ),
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
    failure_class: str | None,
    error_detail: str | None,
    web_search: str | None,
) -> int:
    """The ONE place that calls the row writer. (A failure class outside the closed set cannot
    reach it: ``WebSearchError`` refuses one at construction.) A write the database did not
    accept is logged at ERROR with the call's identifiers (never caller text) and raised as
    :class:`RowNotStoredError`."""
    status = "failed" if failure_class else "success"
    stored = await _persist_interaction(
        project,
        source,
        question,
        answer,
        0,
        0,
        session_id,
        model[:128],
        user.user_id,
        status=status,
        failure_class=failure_class,
        error_detail=error_detail,
        duration_ms=int((time.perf_counter() - started) * 1000),
        event_class=EVENT_CLASS_WEB_SEARCH,
        web_search=web_search,
    )
    if stored is None:
        logger.error(
            "web search audit row not stored",
            extra={
                "user_id": user.user_id,
                "session_id": session_id,
                "trace_id": telemetry.current_trace_id_hex(),
                "status": status,
                "failure_class": failure_class,
            },
        )
        raise RowNotStoredError(failure_class or "success")
    return stored


def _project_of(request: Request) -> str:
    project = _resolve_project(request, {})
    return project if len(project.strip()) <= _PROJECT_MAX_CHARS else _FALLBACK_PROJECT


async def _write_failed_rows(
    *,
    request: Request,
    user: UserContext,
    query: str | None,
    session_id: str | None,
    started: float,
    error: WebSearchError,
) -> None:
    """One failed row, in two steps: first with the bounded caller text (the query, when it is
    a storable string and not itself the reason for the refusal); only when the database
    REFUSES that, a fallback row that stores no caller text. A database that refuses both
    is already logged at ERROR; the caller still gets the mapped error."""
    detail = error.error_detail
    if query is not None:
        with contextlib.suppress(RowNotStoredError):
            await _store_row(
                project=_project_of(request),
                source=_detect_source(request),
                user=user,
                model="",
                session_id=session_id,
                started=started,
                question=query,
                answer="",
                failure_class=error.failure_class,
                error_detail=detail,
                web_search=None,
            )
            return
        detail = _FALLBACK_DETAIL
    with contextlib.suppress(RowNotStoredError), bound_message_id(None):
        await _store_row(
            project=_FALLBACK_PROJECT,
            source=_FALLBACK_SOURCE,
            user=user,
            model="",
            session_id=_compute_session_id(_FALLBACK_SOURCE, "", user.user_id),
            started=started,
            question="",
            answer="",
            failure_class=error.failure_class,
            error_detail=detail,
            web_search=None,
        )


def _result_entries(results: list[SearchResult]) -> list[dict[str, Any]]:
    return [
        {"rank": i, "title": r.title, "url": r.url, "snippet": r.snippet}
        for i, r in enumerate(results, start=1)
    ]


def _policy_record(read: ReadPolicy) -> dict[str, Any]:
    return {"outcome": read.outcome, "sha256": read.sha256, "etag": read.etag}


@router.post("/web/search", response_model=None)
async def web_search(
    request: Request,
    client: httpx.AsyncClient = Depends(get_web_search_client),
    fetcher: PageFetcher = Depends(get_page_fetcher),
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:web_search"]),
    user: UserContext = Depends(require_user),
) -> Response:
    """Search the web through the configured provider; one audit row per call.

    ``X-AuditTrace-Message-Id`` and ``X-Session-Id`` tie the row to the console turn that
    asked for it. The answer carries the results, the pages read (by hash) and
    ``model_context``, the exact text the console gives the model.
    """
    with contextlib.ExitStack() as scope:
        scope.enter_context(bound_message_id(header_message_id(request)))
        return await _search(request, client, fetcher, user, scope)


async def _search(
    request: Request,
    client: httpx.AsyncClient,
    fetcher: PageFetcher,
    user: UserContext,
    scope: contextlib.ExitStack,
) -> Response:
    settings = get_settings()
    started = time.perf_counter()
    deadline = time.monotonic() + settings.web_search_total_timeout_s
    session_id: str | None = header_session_id(request)
    payload: Any = None
    query: str | None = None
    with telemetry.start_span("web_search.query"):
        try:
            try:
                payload = await request.json()
            except Exception:  # noqa: BLE001 - any parse failure is a 400
                payload = None
            query = request_validation.storable_query(payload)
            session_id = _resolve_session_id(
                request, _detect_source(request), query or "", user.user_id
            )
            scope.enter_context(bound_session_id(session_id))
            search = request_validation.parse_request(payload)
            provider = selection.select_provider(settings)
            if provider is None:
                raise WebSearchError(
                    "web_search_not_configured",
                    501,
                    "Web search is not enabled on this deployment.",
                    error_detail="web_search_provider is empty",
                )
            read = await policy.current()
            engines = engine_selection.resolve(settings.web_search_engines, read)
            if engines is not None:
                provider.refuse_query(search.query)
            await rate_limit.spend(user.user_id, settings.web_search_rate_per_hour)
            # The total deadline bounds the whole flow: the provider call may not outlast
            # it (min), and the page stage ends at ``deadline`` (pages.read_pages).
            answer = await provider.search(
                client,
                search.query,
                max_results=search.max_results,
                language=search.language,
                timeout_s=min(
                    settings.web_search_provider_timeout_s,
                    settings.web_search_total_timeout_s,
                ),
                engines=engines,
            )
            results = answer.results
            records = pages.cap_excerpts(
                await pages.read_pages(
                    fetcher,
                    results,
                    read,
                    count=search.fetch_pages,
                    deadline=deadline,
                ),
                total_chars=settings.web_search_excerpt_total_chars,
            )
            entries = [
                pages.page_entry(rank, results[rank - 1].url, record)
                for rank, record in enumerate(records, start=1)
            ]
            result_entries = _result_entries(results)
            context = envelope.model_context(
                search.query,
                result_entries,
                [
                    {"url": e["url"], "excerpt": r.excerpt}
                    for e, r in zip(entries, records, strict=True)
                    if r.fetch == "fetched"
                ],
            )
            record: dict[str, Any] = {
                "version": _RECORD_VERSION,
                "provider": provider.name,
                "provider_host": provider.host,
                "results": result_entries,
                "pages": entries,
                "policy": _policy_record(read),
            }
            if engines is not None:
                record["engines"] = {
                    "sent": list(engines),
                    "answered": list(answer.answered),
                    "unresponsive": list(answer.unresponsive),
                }
            record_json = _canonical(record)
            row_id = await _store_row(
                project=_project_of(request),
                source=_detect_source(request),
                user=user,
                model=provider.name,
                session_id=session_id,
                started=started,
                question=search.query,
                answer=context,
                failure_class=None,
                error_detail=None,
                web_search=record_json,
            )
        except Exception as exc:  # noqa: BLE001 - the route-level last resort, see _as_error
            error = _as_error(exc, user, session_id)
            await _write_failed_rows(
                request=request,
                user=user,
                query=query,
                session_id=session_id,
                started=started,
                error=error,
            )
            telemetry.set_current_span_attributes(_span(user, failure=error))
            metric.record_search("query", error.failure_class)
            return _error_response(error)
        telemetry.set_current_span_attributes(
            {
                **_span(
                    user,
                    provider=provider.name,
                    results=len(results),
                    pages=len(records),
                ),
                **(
                    {"audittrace.web_search.engines_sent": len(engines)}
                    if engines is not None
                    else {}
                ),
            }
        )
        logger.info(
            "web search answered",
            extra={
                "user_id": user.user_id,
                "session_id": session_id,
                "trace_id": telemetry.current_trace_id_hex(),
                "results": len(results),
                "pages": len(records),
                "policy_outcome": read.outcome,
                "policy_served_from_cache": read.served_from_cache,
                "engines": list(engines) if engines is not None else None,
            },
        )
    metric.record_search("query", "success")
    return JSONResponse(
        {
            "contract": CONTRACT,
            "interaction_id": row_id,
            "trace_id": telemetry.current_trace_id_hex() or "",
            "provider": provider.name,
            "query": search.query,
            "results": result_entries,
            "pages": entries,
            "model_context": context,
        }
    )


def _span(
    user: UserContext,
    *,
    provider: str | None = None,
    results: int | None = None,
    pages: int | None = None,
    failure: WebSearchError | None = None,
) -> dict[str, Any]:
    """Names and counts only: never the query, a URL, a host, a key or a header value."""
    attributes: dict[str, Any] = {
        "user.id": user.user_id,
        "langfuse.user.id": user.user_id,
    }
    if provider is not None:
        attributes["audittrace.web_search.provider"] = provider
    if results is not None:
        attributes["audittrace.web_search.results"] = results
    if pages is not None:
        attributes["audittrace.web_search.pages"] = pages
    if failure is not None:
        attributes["audittrace.web_search.failure_class"] = failure.failure_class
    return attributes


def _as_error(
    exc: Exception, user: UserContext, session_id: str | None
) -> WebSearchError:
    """The classified error for ``exc``: itself when it is a ``WebSearchError``; a row the
    database refused is 503; anything else is the LAST RESORT, so no exception can leave a
    call without its one failed row. The last resort stores only the exception TYPE name,
    never its text (which can echo caller or provider input)."""
    if isinstance(exc, WebSearchError):
        return exc
    if isinstance(exc, RowNotStoredError):
        return WebSearchError(
            "web_search_not_recorded",
            503,
            "The search could not be recorded, so nothing of it is returned.",
            error_detail="the audit row was not stored",
        )
    logger.exception(
        "web search: unclassified failure",
        extra={
            "user_id": user.user_id,
            "session_id": session_id,
            "trace_id": telemetry.current_trace_id_hex(),
        },
    )
    return WebSearchError(
        "web_search_provider_error",
        502,
        "The search provider failed to complete this request. Try again in a moment.",
        error_detail=f"unclassified failure: {type(exc).__name__}",
    )
