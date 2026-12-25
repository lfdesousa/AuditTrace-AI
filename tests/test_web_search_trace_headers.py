"""B6 WEB-SEARCH-AUDITED ADDENDUM-1, B1 and B2 -- what leaves with a search, and what
our own telemetry keeps of it (RED at base, except the declared controls).

B1 (gate r1): the plain ``client`` fixture has no span context and no instrumentor, so a
"no traceparent" assertion there cannot fail. This rig is the image route's (gate r3 O6 of
IMAGES-AUDITED): an SDK ``TracerProvider`` with an in-memory exporter, the httpx
instrumentor attached to it, the vulnerable ``traceparent + baggage`` textmap, a server
hook that puts baggage in the current context, and a REAL loopback server.

B2 (gate r1): a leak check on ``record.getMessage()`` misses ``extra=`` fields, which
``StructuredFormatter`` ships to Loki (#457), misses a direct ``span.set_attribute`` and
misses ``@log_call`` input capture. ``leaks()`` below reads the FORMATTED json line of
every record and every attribute of every EXPORTED span. Three controls prove the
instrument can fail on each of the three shapes (they pass at base, by design).

Neuters (each alone, all [P] until an implementation exists):
  B1-N1 remove ``suppress_http_instrumentation()`` around the provider call
        -> ``test_the_provider_and_the_pages_receive_only_the_allow_listed_headers`` and
           ``test_no_exported_span_carries_the_query_or_a_url`` RED;
  B1-N2 the same around the page fetch -> the same two RED (the page request);
  B2-N1 ``logger.info("search done", extra={"query": query})`` in the route
        -> ``test_no_formatted_log_line_carries_the_query_or_a_url`` RED;
  B2-N2 ``span.set_attribute("q", query)`` on the span of ``start_span``
        -> ``test_no_exported_span_carries_the_query_or_a_url`` RED;
  B2-N3 ``@log_call(logger=logger)`` on the route or on a provider method
        -> ``test_no_exported_span_carries_the_query_or_a_url`` AND
           ``test_log_call_is_absent_or_captures_nothing`` RED.
"""

from __future__ import annotations

import ast
import json
import logging
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry import baggage, propagate, trace
from opentelemetry import context as otel_context
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from audittrace import config, dependencies, telemetry
from audittrace.logging_config import StructuredFormatter, log_call
from audittrace.server import create_app
from tests._web_search_modules import new_modules as _all_new_modules
from tests._web_search_rig import QUERY, post_search, world

ALLOW_LIST = {"accept", "accept-encoding", "connection", "host", "user-agent"}
FORGED_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
POISON = {
    "Cookie": "sid=COOKIE-SENTINEL-1",
    "X-Session-Id": "SESSION-SENTINEL-2",
    "X-AuditTrace-Message-Id": "MESSAGE-SENTINEL-3",
    "X-Forwarded-For": "203.0.113.77",
    "traceparent": f"00-{FORGED_TRACE}-00f067aa0ba902b7-01",
    "tracestate": "TRACESTATE-SENTINEL-6=1",
    "baggage": "BAGGAGE-SENTINEL-7=1",
}
# What must never sit in a log line or a span attribute: the query, a word of it, the
# provider's query string, a result host and a result path.
SENTINELS = (QUERY, "Lavaux", "q=", "pages.example", "/lavaux")
NEW_LOGGERS = ("audittrace.routes.web_search", "audittrace.services.web_search")


def leaks(records: list[logging.LogRecord], spans: list[Any]) -> list[str]:
    """Every place a sentinel shows: formatted log lines and exported span attributes."""
    formatter = StructuredFormatter()
    found: list[str] = []
    for record in records:
        line = formatter.format(record)
        found += [f"log {record.name}: {s!r}" for s in SENTINELS if s in line]
    for span in spans:
        flat = json.dumps({k: str(v) for k, v in (span.attributes or {}).items()})
        found += [
            f"span {span.name}: {s!r}" for s in SENTINELS if s in flat or s in span.name
        ]
    return found


def _baggage_hook(span: Any, scope: Any) -> None:
    otel_context.attach(baggage.set_baggage("langfuse_user_id", "in-process"))


class Run:
    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.client: TestClient | None = None


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, test_container: Any) -> Iterator[Run]:
    state = Run()
    state.provider.add_span_processor(SimpleSpanProcessor(state.exporter))
    instrumentor = HTTPXClientInstrumentor()
    was_attached = instrumentor.is_instrumented_by_opentelemetry
    with ExitStack() as stack:
        stack.callback(state.provider.shutdown)
        stack.callback(config.get_settings.cache_clear)
        if was_attached:
            instrumentor.uninstrument()
            stack.callback(instrumentor.instrument)
        instrumentor.instrument(tracer_provider=state.provider)
        stack.callback(instrumentor.uninstrument)
        monkeypatch.setattr(
            telemetry, "_tracer", state.provider.get_tracer("web-search-test")
        )
        # The lifespan declines its own instrumentation; this rig attached its own.
        monkeypatch.setenv("AUDITTRACE_TRACING_ENABLED", "false")
        config.get_settings.cache_clear()
        monkeypatch.setattr(dependencies, "container", test_container)
        app = create_app()
        FastAPIInstrumentor.uninstrument_app(app)
        app.middleware_stack = None
        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=state.provider, server_request_hook=_baggage_hook
        )
        # AFTER create_app (it installs the server-minted policy): the vulnerable default.
        stack.callback(propagate.set_global_textmap, propagate.get_global_textmap())
        propagate.set_global_textmap(
            CompositePropagator(
                [TraceContextTextMapPropagator(), W3CBaggagePropagator()]
            )
        )
        state.client = stack.enter_context(
            TestClient(app, raise_server_exceptions=False)
        )
        yield state


def _spans(state: Run) -> list[Any]:
    return list(state.exporter.get_finished_spans())


# ---------------------------------------------------------------- controls (green at base)
def test_control_the_instrument_catches_an_extra_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B2 control: the realistic leak. ``getMessage()`` is clean; the formatted line is not."""
    with caplog.at_level(logging.INFO, logger="audittrace.services.web_search.control"):
        logging.getLogger("audittrace.services.web_search.control").info(
            "search done", extra={"query": QUERY}
        )
    (record,) = caplog.records
    assert QUERY not in record.getMessage()
    assert leaks([record], []) != []


def test_control_the_instrument_catches_a_direct_span_attribute(run: Run) -> None:
    """B2 control: an attribute set on the span itself, not through the telemetry helper."""
    with run.provider.get_tracer("control").start_as_current_span(
        "web_search.query"
    ) as span:
        span.set_attribute("q", QUERY)
    assert leaks([], _spans(run)) != []


def test_control_the_instrument_catches_log_call_input_capture(run: Run) -> None:
    """B2 control: ``@log_call`` (``include_input`` defaults to True) writes its arguments
    into the span of the decorated call."""

    @log_call(logger=logging.getLogger("audittrace.services.web_search.control"))
    def search(query: str) -> int:
        return len(query)

    search(QUERY)
    assert leaks([], _spans(run)) != []


# ------------------------------------------------------------------------------ B1 (RED)
def test_the_control_an_ordinary_call_of_the_same_client_carries_trace_headers_and_a_url_span(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control on the route's OWN shared client: outside the suppression it sends
    ``traceparent`` and ``baggage`` AND leaves an httpx span that holds ``?q=``. Without
    this, "no header, no span" below could mean "never instrumented"."""
    assert run.client is not None
    shared: httpx.AsyncClient = run.client.app.state.web_search_client  # type: ignore[attr-defined]
    tracer = trace.get_tracer("control")
    with world(monkeypatch) as web:

        async def ordinary_call() -> None:
            with tracer.start_as_current_span("control"), ExitStack() as stack:
                stack.callback(
                    otel_context.detach,
                    otel_context.attach(baggage.set_baggage("k", "v")),
                )
                await shared.get(
                    web.base_url + "/search", params={"q": QUERY, "format": "json"}
                )

        run.client.portal.call(ordinary_call)
        assert {"traceparent", "baggage"} <= set(web.requests[-1]["headers"])
    assert any(
        "q=" in str(v) for span in _spans(run) for v in (span.attributes or {}).values()
    )


@pytest.mark.parametrize("provider", ["searxng", "api"])
def test_the_provider_and_the_pages_receive_only_the_allow_listed_headers(
    run: Run, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    with world(monkeypatch, provider=provider) as web:
        assert post_search(run.client, headers=POISON).status_code == 200
        provider_call, page_fetch = web.requests
    allowed = ALLOW_LIST | ({"authorization"} if provider == "api" else set())
    assert set(provider_call["headers"]) == allowed
    assert set(page_fetch["headers"]) == ALLOW_LIST
    assert page_fetch["headers"]["accept-encoding"] == "identity"
    sent = json.dumps([provider_call["headers"], page_fetch["headers"]])
    for value in (*POISON.values(), FORGED_TRACE, "token-for-"):
        assert value not in sent


def test_no_exported_span_carries_the_query_or_a_url(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    with world(monkeypatch) as web:
        assert post_search(run.client).status_code == 200
        outbound = f"127.0.0.1:{web.port}"
    spans = _spans(run)
    names = sorted(s.name for s in spans if s.name.startswith("web_search."))
    assert names == ["web_search.fetch", "web_search.query"], [s.name for s in spans]
    assert leaks([], spans) == []
    # no httpx span at all for the two outbound calls: the suppression covers the span too
    assert not [
        s.name
        for s in spans
        if outbound in json.dumps({k: str(v) for k, v in (s.attributes or {}).items()})
    ]


# ------------------------------------------------------------------------------ B2 (RED)
def test_no_formatted_log_line_carries_the_query_or_a_url(
    run: Run, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), world(monkeypatch):
        assert post_search(run.client).status_code == 200
    mine = [r for r in caplog.records if r.name.startswith(NEW_LOGGERS)]
    assert mine, "the route logs at least its outcome line"
    assert leaks(mine, []) == []
    for record in mine:
        assert {"user_id", "session_id", "trace_id"} <= set(record.__dict__), (
            record.getMessage()
        )


def test_a_failed_search_leaks_nothing_either(
    run: Run, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), world(monkeypatch) as web:
        web.provider_answer = lambda: (
            500,
            {"content-type": "text/plain"},
            f"upstream said {QUERY}".encode(),
        )
        assert post_search(run.client).status_code == 502
    assert (
        leaks(
            [r for r in caplog.records if r.name.startswith(NEW_LOGGERS)], _spans(run)
        )
        == []
    )


def test_log_call_is_absent_or_captures_nothing() -> None:
    """Section 13 as amended: no ``@log_call`` in the new modules unless BOTH
    ``include_input=False`` and ``include_output=False`` are written at the site."""
    files = _all_new_modules()
    assert len(files) >= 12, [f.name for f in files]
    for path in files:
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                if "log_call" not in ast.unparse(decorator):
                    continue
                keywords = {
                    k.arg: ast.unparse(k.value)
                    for k in getattr(decorator, "keywords", [])
                }
                assert (
                    keywords.get("include_input") == "False"
                    and keywords.get("include_output") == "False"
                ), f"{path.name}:{node.lineno}"
