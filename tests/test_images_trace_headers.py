"""IMAGES-AUDITED AC-C6, AC-C6b, S5 (ADDENDUM-2 section 7), AC8 -- what an image provider
may receive, over a REAL socket, through the route's own shared client.

The operator decision of 2026-12-01: no ``traceparent`` and no other trace or baggage header
goes to a third-party image provider; our row and our spans keep the trace. The
``httpx.MockTransport`` is NOT wrapped by the httpx instrumentor (measured), so a test on it
would be vacuous: the fake upstream here is a loopback HTTP server, the instrumentor is
attached to an SDK ``TracerProvider``, a span and a baggage entry are current, and the
global textmap is the SDK default (traceparent + baggage), the vulnerable one.

Guards: the outbound header NAMES are an EQUALITY with the allow-list (a new name is RED,
no list of tracing formats needed); a poisoned inbound request (JWT, cookie, session id,
message id, forwarded-for, traceparent, tracestate, baggage) shows none of its values
upstream; the positive control proves the instrumentor really injects on this same client.

Neuters (each alone): C6-N1 remove ``suppress_http_instrumentation()`` from
``services/images/upstream.py`` -> ``test_the_upstream_receives_only_the_allow_listed_headers``
and ``test_no_poisoned_value_reaches_the_upstream`` RED (``baggage``, ``traceparent``
arrive); C6-N2 copy the inbound ``Cookie`` -> the same two RED; C6-N3 copy the inbound
``Authorization`` -> ``test_no_poisoned_value_reaches_the_upstream`` RED.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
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
from audittrace.server import create_app
from tests._evidence_rig import all_rows, bearer, identity
from tests._images_rig import (
    JPEG,
    PATH,
    QUERY_SCOPE,
    USER,
    FakeUpstream,
    good_request,
    image_body,
    ok,
    sha256,
)

ALLOW_LIST = {
    "accept",
    "accept-encoding",
    "authorization",
    "connection",
    "content-length",
    "content-type",
    "host",
    "user-agent",
}
PROVIDER_KEY = "provider-key-0123456789"
FORGED_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
POISON = {
    "Cookie": "sid=COOKIE-SENTINEL-1",
    "X-Session-Id": "SESSION-SENTINEL-2",
    "X-AuditTrace-Message-Id": "MESSAGE-SENTINEL-3",
    "X-Forwarded-For": "203.0.113.77",
    "X-Forwarded-Host": "FWD-HOST-SENTINEL-4.example",
    "X-Forwarded-Proto": "FWD-PROTO-SENTINEL-5",
    "traceparent": f"00-{FORGED_TRACE}-00f067aa0ba902b7-01",
    "tracestate": "TRACESTATE-SENTINEL-6=1",
    "baggage": "BAGGAGE-SENTINEL-7=1",
}
SENTINELS = [
    *(v for k, v in POISON.items() if k not in ("traceparent",)),
    FORGED_TRACE,
    f"token-for-{USER}",
]


def _baggage_hook(span: Any, scope: Any) -> None:
    """The request carries baggage in its CURRENT context, as an instrumented server's."""
    otel_context.attach(baggage.set_baggage("langfuse_user_id", "in-process"))


class Run:
    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.fake = FakeUpstream()
        self.client: TestClient | None = None


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, test_container: Any) -> Iterator[Run]:
    state = Run()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(state.exporter))
    saved_textmap = propagate.get_global_textmap()
    instrumentor = HTTPXClientInstrumentor()
    was_attached = instrumentor.is_instrumented_by_opentelemetry
    if was_attached:
        instrumentor.uninstrument()
    instrumentor.instrument(tracer_provider=provider)
    monkeypatch.setattr(telemetry, "_tracer", provider.get_tracer("images-test"))
    with state.fake:
        state.fake.respond = lambda _i: ok(image_body(JPEG))
        # The lifespan declines its own instrumentation; this test attached its own.
        monkeypatch.setenv("AUDITTRACE_TRACING_ENABLED", "false")
        monkeypatch.setenv("AUDITTRACE_IMAGES_URL", state.fake.base_url)
        monkeypatch.setenv("AUDITTRACE_IMAGES_API_KEY", PROVIDER_KEY)
        config.get_settings.cache_clear()
        monkeypatch.setattr(dependencies, "container", test_container)
        app = create_app()
        FastAPIInstrumentor.uninstrument_app(app)
        app.middleware_stack = None
        FastAPIInstrumentor.instrument_app(
            app, tracer_provider=provider, server_request_hook=_baggage_hook
        )
        # AFTER create_app (which installs the server-minted policy): the vulnerable SDK
        # default, so a missing suppression is visible as traceparent AND baggage.
        propagate.set_global_textmap(
            CompositePropagator(
                [TraceContextTextMapPropagator(), W3CBaggagePropagator()]
            )
        )
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                state.client = client
                yield state
        finally:
            propagate.set_global_textmap(saved_textmap)
            instrumentor.uninstrument()
            if was_attached:
                instrumentor.instrument()
            config.get_settings.cache_clear()
            provider.shutdown()


def _post(state: Run, **headers: str) -> Any:
    assert state.client is not None
    with identity(USER, QUERY_SCOPE):
        return state.client.post(
            PATH, json=good_request(), headers={**bearer(USER), **headers}
        )


def test_the_control_an_ordinary_call_of_the_same_client_carries_trace_headers(
    run: Run,
) -> None:
    """Positive control (gate r3 O6): the route's OWN shared client, called directly
    inside a span with baggage, outside the suppression, DOES send ``traceparent`` and
    ``baggage``. Without this, an empty allow-list result could mean "never instrumented"."""
    assert run.client is not None
    shared: httpx.AsyncClient = run.client.app.state.images_client  # type: ignore[attr-defined]
    tracer = trace.get_tracer("control")

    async def ordinary_call() -> None:
        with tracer.start_as_current_span("control"):
            token = otel_context.attach(baggage.set_baggage("k", "v"))
            try:
                await shared.post(run.fake.base_url + "/images/generations", json={})
            finally:
                otel_context.detach(token)

    run.client.portal.call(ordinary_call)
    names = set(run.fake.requests[-1]["header_names"])
    assert {"traceparent", "baggage"} <= names, names


def test_the_upstream_receives_only_the_allow_listed_headers(run: Run) -> None:
    assert _post(run, **POISON).status_code == 200
    (seen,) = run.fake.requests
    assert set(seen["header_names"]) == ALLOW_LIST
    assert seen["headers"]["authorization"] == f"Bearer {PROVIDER_KEY}"
    assert seen["headers"]["content-type"] == "application/json"


def test_no_poisoned_value_reaches_the_upstream(run: Run) -> None:
    _post(run, **POISON)
    (seen,) = run.fake.requests
    names = set(seen["header_names"])
    for denied in (
        "cookie",
        "x-session-id",
        "x-audittrace-message-id",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "traceparent",
        "tracestate",
        "baggage",
    ):
        assert denied not in names, denied
    haystack = " ".join(seen["headers"].values()) + seen["body"].decode()
    for sentinel in SENTINELS:
        assert sentinel not in haystack, sentinel
    assert json.loads(seen["body"])["user"] == sha256(USER.encode())[:16]


def test_the_keyless_default_route_sends_no_authorization(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUDITTRACE_IMAGES_API_KEY", "")
    config.get_settings.cache_clear()
    assert _post(run, **POISON).status_code == 200
    assert set(run.fake.requests[0]["header_names"]) == ALLOW_LIST - {"authorization"}


async def test_the_row_and_the_span_keep_the_trace(run: Run) -> None:
    """AC-C6b: the trace stays on OUR side: the row's ``trace_id`` is the request's, the
    ``images.generate`` span names the upstream host, and neither carries a provider
    header value or a key."""
    _post(run, **POISON)
    spans = run.exporter.get_finished_spans()
    server = [s for s in spans if s.kind == trace.SpanKind.SERVER]
    generate = [s for s in spans if s.name == "images.generate"]
    assert len(server) == 1 and len(generate) == 1
    request_trace = format(server[0].context.trace_id, "032x")
    assert format(generate[0].context.trace_id, "032x") == request_trace
    (row,) = await all_rows()
    assert row.trace_id == request_trace
    attributes = dict(generate[0].attributes or {})
    assert attributes["server.address"] == run.fake.host
    assert attributes["gen_ai.operation.name"] == "image_generation"
    assert attributes["gen_ai.request.model"] == "flux"
    assert attributes["audittrace.images.count"] == 1
    assert attributes["audittrace.images.bytes_total"] == len(JPEG)
    shown = json.dumps(attributes, default=str) + (row.error_detail or "")
    assert PROVIDER_KEY not in shown
    for sentinel in SENTINELS:
        assert sentinel not in shown, sentinel


def test_no_span_attribute_or_log_line_carries_the_image(
    run: Run, caplog: pytest.LogCaptureFixture
) -> None:
    """AC8, fail-closed: neither the base64 nor the raw bytes nor the prompt-free key is in
    any attribute of any span of the call or in any log line."""
    import base64

    encoded = base64.b64encode(JPEG).decode()
    with caplog.at_level("DEBUG"):
        _post(run, **POISON)
    surfaces = [
        json.dumps(dict(s.attributes or {}), default=str)
        for s in run.exporter.get_finished_spans()
    ]
    surfaces.append(caplog.text)
    for text in surfaces:
        assert encoded[:32] not in text
        assert JPEG[:16].hex() not in text
        assert PROVIDER_KEY not in text


def _unused(_: asyncio.AbstractEventLoop) -> None:  # pragma: no cover
    return None
