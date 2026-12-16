"""The web fetcher: the ONLY workload that reads pages from the public internet (B6
WEB-SEARCH-AUDITED, ADDENDUM-1 S1).

Its own process, its own service account, its own egress policy. It applies every page
rule itself (``services.web_search.page_fetcher``: URL rules, the read-policy ``hosts`` it
is handed, the address rule on every resolved address, manual redirects, byte cap, deadline)
and answers the RECORD of the page with a bounded excerpt, never the page. It holds no
credential, no database and no object-storage access, and it exports no telemetry: no
``init_telemetry``, no instrumentor. It reads ``traceparent`` only to log the caller's trace
id (never a URL, host, address or user).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    get_current_span,
    use_span,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ConfigDict

from audittrace.config import get_settings
from audittrace.logging_config import setup_logging
from audittrace.services.web_search import page_fetcher
from audittrace.services.web_search.fetch_limits import FetchLimits
from audittrace.services.web_search.remote_page_fetcher import build_client

logger = logging.getLogger(__name__)


class FetchRequest(BaseModel):
    """``{url, hosts}`` and nothing else: no header, no cookie, no method."""

    model_config = ConfigDict(extra="forbid", strict=True)

    url: str
    hosts: list[str]


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if not logging.root.handlers:
        # Its own process under uvicorn: the root logger is bare, so lines would not reach
        # stdout as structured JSON. A host that already configured logging is left alone.
        setup_logging(settings.log_level, structured=settings.log_format == "json")
    async with build_client() as client:
        app.state.web_search_client = client
        yield
    app.state.web_search_client = None


app = FastAPI(
    title="audittrace-web-fetcher",
    lifespan=_lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    # Native FastAPI telemetry OFF, as in the memory server (pinned by
    # tests/test_fastapi_native_telemetry_off.py): the fetcher exports nothing.
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "auto_configure": False,
    },
)


def _caller_span_context(request: Request) -> SpanContext | None:
    """The span context of the incoming ``traceparent``, or None when absent or invalid."""
    context = TraceContextTextMapPropagator().extract(dict(request.headers))
    span_context = get_current_span(context).get_span_context()
    return span_context if span_context.is_valid else None


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/internal/fetch")
async def fetch(body: FetchRequest, request: Request) -> JSONResponse:
    """Read one page. The caller's trace context is made current for the whole call, so every
    log line carries the CALLER's trace id (read from ``traceparent``; nothing is exported)."""
    caller = _caller_span_context(request)
    with contextlib.ExitStack() as scope:
        if caller is not None:
            scope.enter_context(use_span(NonRecordingSpan(caller)))
        return await _fetch(body, request)


async def _fetch(body: FetchRequest, request: Request) -> JSONResponse:
    async with contextlib.AsyncExitStack() as stack:
        client: httpx.AsyncClient | None = getattr(
            request.app.state, "web_search_client", None
        )
        if client is None:
            # An ASGI transport that does not run the lifespan: a client for this request
            # only, closed on every path (the lifespan owns the shared one when it runs).
            client = await stack.enter_async_context(build_client())
        record = await page_fetcher.fetch_page(
            client,
            body.url,
            body.hosts,
            FetchLimits.from_settings(get_settings()),
        )
    document: dict[str, Any] = record.as_dict()
    logger.info("page fetch answered", extra={"fetch": record.fetch})
    return JSONResponse(document)
