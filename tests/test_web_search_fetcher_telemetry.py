"""B6 WEB-SEARCH-AUDITED ADDENDUM-2, C4 -- the fetcher process: what leaves with a page
fetch and what its own telemetry keeps (RED at base, except the declared control).

Gate r2 S2: ADDENDUM-1 closed B1 and B2 for the memory-server process only. Page fetches
run in ``audittrace.web_fetcher`` (its own process), which receives ``traceparent`` and
baggage from the memory server. The same rig and the same ``leaks()`` instrument are run
here against the fetcher app.

Stance (ADDENDUM-2 section 4): the fetcher exports nothing (no exporter, no meter, no
client instrumentor; its NetworkPolicy has no collector rule), wraps every page request
in ``suppress_http_instrumentation()`` all the same, and logs through module loggers with
the caller's ``trace_id`` and never a URL, a host or page text.

Neuters (each alone; [P] until the fetcher exists, except the control):
  C4-N1 remove ``suppress_http_instrumentation()`` around the page request
        -> ``test_a_page_receives_only_the_allow_listed_headers`` and
           ``test_no_span_of_the_page_call_and_no_url_in_any_span`` RED;
  C4-N2 ``logger.info("fetched", extra={"url": url})`` in the fetcher
        -> ``test_no_formatted_fetcher_log_line_carries_a_url_and_each_carries_the_trace_id`` RED;
  C4-N3 drop ``trace_id`` from the line -> the same test RED;
  C4-N4 call ``telemetry.init_telemetry`` or ``HTTPXClientInstrumentor().instrument()``
        in the fetcher's lifespan -> ``test_the_fetcher_starts_no_exporter_and_no_instrumentor`` RED;
  C4-N5 forward the incoming headers to the page -> the header test RED.
"""

from __future__ import annotations

import ast
import importlib
import json
import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry import baggage, propagate, trace
from opentelemetry import context as otel_context
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from audittrace import telemetry
from tests._web_search_modules import ROOT
from tests._web_search_rig import PUBLIC_V4, FakeWeb, world
from tests.test_web_search_trace_headers import ALLOW_LIST, FORGED_TRACE, POISON, leaks

FETCH = "/internal/fetch"
PAGE = {"url": "http://pages.example/lavaux", "hosts": ["pages.example"]}
FETCHER_LOGGERS = ("audittrace.web_fetcher", "audittrace.services.web_search")
ALLOWED_OTEL_IMPORTS = {
    "opentelemetry.instrumentation.utils",
    "opentelemetry.trace.propagation.tracecontext",
    "opentelemetry.trace",
}


class Rig:
    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()

    def spans(self) -> list[Any]:
        return list(self.exporter.get_finished_spans())


@contextmanager
def fetcher_rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    """The vulnerable surroundings: an SDK provider with an in-memory exporter, the httpx
    instrumentor attached to it, the ``traceparent + baggage`` textmap. A fetcher that
    relied on "nothing is installed in my process" would leak here."""
    rig = Rig()
    rig.provider.add_span_processor(SimpleSpanProcessor(rig.exporter))
    instrumentor = HTTPXClientInstrumentor()
    was_attached = instrumentor.is_instrumented_by_opentelemetry
    with ExitStack() as stack:
        stack.callback(rig.provider.shutdown)
        if was_attached:
            instrumentor.uninstrument()
            stack.callback(instrumentor.instrument)
        instrumentor.instrument(tracer_provider=rig.provider)
        stack.callback(instrumentor.uninstrument)
        monkeypatch.setattr(
            telemetry, "_tracer", rig.provider.get_tracer("web-fetcher-test")
        )
        stack.callback(propagate.set_global_textmap, propagate.get_global_textmap())
        propagate.set_global_textmap(
            CompositePropagator(
                [TraceContextTextMapPropagator(), W3CBaggagePropagator()]
            )
        )
        yield rig


def fetcher_app() -> Any:
    return importlib.import_module("audittrace.web_fetcher").app


def flat(span: Any) -> str:
    return json.dumps({k: str(v) for k, v in (span.attributes or {}).items()})


# ------------------------------------------------------------- control (green at base)
def test_control_in_this_rig_an_ordinary_httpx_call_sends_trace_headers_and_leaves_a_url_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rig can fail: without a suppression, an httpx call made inside a span sends
    ``traceparent`` and ``baggage`` and exports a span that holds the URL."""
    import anyio

    with fetcher_rig(monkeypatch) as rig, FakeWeb() as web:
        web.page("127.0.0.1/lavaux")

        async def ordinary_call() -> None:
            async with httpx.AsyncClient() as client:
                with (
                    rig.provider.get_tracer("control").start_as_current_span("control"),
                    ExitStack() as stack,
                ):
                    stack.callback(
                        otel_context.detach,
                        otel_context.attach(baggage.set_baggage("k", "v")),
                    )
                    await client.get(web.base_url + "/lavaux")

        anyio.run(ordinary_call)
        (request,) = web.requests
        assert {"traceparent", "baggage"} <= set(request["headers"])
        assert any("/lavaux" in flat(span) for span in rig.spans())


# ------------------------------------------------------------------------------ RED
def test_the_control_the_fetchers_own_client_leaks_outside_the_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive control on the fetcher's OWN lifespan client: "no header, no span" below
    cannot mean "this client is never instrumented"."""
    with (
        fetcher_rig(monkeypatch) as rig,
        world(monkeypatch) as web,
        TestClient(fetcher_app()) as fetcher,
    ):
        shared: httpx.AsyncClient = fetcher.app.state.web_search_client  # type: ignore[attr-defined]
        assert (
            isinstance(shared, httpx.AsyncClient) and shared.follow_redirects is False
        )

        async def ordinary_call() -> None:
            with (
                trace.get_tracer("control").start_as_current_span("control"),
                ExitStack() as stack,
            ):
                stack.callback(
                    otel_context.detach,
                    otel_context.attach(baggage.set_baggage("k", "v")),
                )
                await shared.get(web.base_url + "/lavaux")

        fetcher.portal.call(ordinary_call)
        assert {"traceparent", "baggage"} <= set(web.requests[-1]["headers"])
        assert any("/lavaux" in flat(span) for span in rig.spans())
    assert shared.is_closed is True


def test_a_page_receives_only_the_allow_listed_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        fetcher_rig(monkeypatch),
        world(monkeypatch) as web,
        TestClient(fetcher_app()) as fetcher,
    ):
        response = fetcher.post(FETCH, json=PAGE, headers=POISON)
        (page_fetch,) = web.page_requests()
    assert (response.status_code, response.json()["fetch"]) == (200, "fetched")
    assert set(page_fetch["headers"]) == ALLOW_LIST
    sent = json.dumps(page_fetch["headers"])
    for value in (*POISON.values(), FORGED_TRACE):
        assert value not in sent


def test_no_span_of_the_page_call_and_no_url_in_any_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        fetcher_rig(monkeypatch) as rig,
        world(monkeypatch) as web,
        TestClient(fetcher_app()) as fetcher,
    ):
        assert (
            fetcher.post(FETCH, json=PAGE, headers=POISON).json()["fetch"] == "fetched"
        )
        outbound = f"127.0.0.1:{web.port}"
        spans = rig.spans()
    assert leaks([], spans) == []
    assert not [s.name for s in spans if outbound in flat(s)], (
        "an exported client span of the page call"
    )


@pytest.mark.parametrize(
    "body",
    [
        PAGE,
        {"url": "http://pages.example/lavaux", "hosts": []},
        {"url": "http://169.254.169.254/lavaux", "hosts": ["*"]},
    ],
    ids=["fetched", "refused-host", "refused-address"],
)
def test_no_formatted_fetcher_log_line_carries_a_url_and_each_carries_the_trace_id(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body: dict[str, Any],
) -> None:
    with (
        caplog.at_level(logging.DEBUG),
        fetcher_rig(monkeypatch),
        world(monkeypatch) as web,
        TestClient(fetcher_app()) as fetcher,
    ):
        assert fetcher.post(FETCH, json=body, headers=POISON).status_code == 200
        dialled = f"127.0.0.1:{web.port}"
    mine = [r for r in caplog.records if r.name.startswith(FETCHER_LOGGERS)]
    assert mine, "the fetcher logs at least the outcome of each fetch"
    assert leaks(mine, []) == []
    # K1 (gate r3): the address of the refused page AND the loopback address the rig
    # dials for the fetched page (bare and with its port) are in no record field.
    forbidden = ("169.254.169.254", "127.0.0.1", dialled, PUBLIC_V4)
    formatted = [
        record
        for record in mine
        if any(
            needle in json.dumps({k: str(v) for k, v in record.__dict__.items()})
            for needle in forbidden
        )
    ]
    assert formatted == [], "an address in a log field"
    for record in mine:
        assert record.__dict__.get("trace_id") == FORGED_TRACE, record.getMessage()


def test_the_fetcher_starts_no_exporter_and_no_instrumentor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = fetcher_app()
    started: list[str] = []
    monkeypatch.setattr(
        telemetry, "init_telemetry", lambda *a, **k: started.append("init_telemetry")
    )
    monkeypatch.setattr(
        HTTPXClientInstrumentor, "instrument", lambda self, **k: started.append("httpx")
    )
    with TestClient(app) as fetcher:
        assert fetcher.get("/health").status_code == 200
    assert started == []
    tree = ast.parse((ROOT / "web_fetcher.py").read_text())
    imported = {
        n.module
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom)
        and (n.module or "").startswith("opentelemetry")
    }
    imported |= {
        a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.Import)
        for a in n.names
        if a.name.startswith("opentelemetry")
    }
    assert imported <= ALLOWED_OTEL_IMPORTS, imported
    calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not [
        c
        for c in calls
        if c.endswith(
            (
                "init_telemetry",
                ".instrument",
                ".instrument_app",
                "set_tracer_provider",
                "set_meter_provider",
            )
        )
    ], calls


def test_the_page_request_is_made_inside_the_suppression_in_the_one_shared_fetch_path() -> (
    None
):
    """One implementation serves both processes: the suppression sits in ``page_fetcher.py``
    (used by ``LocalPageFetcher`` and by the fetcher app), imported as the image route does."""
    tree = ast.parse((ROOT / "services" / "web_search" / "page_fetcher.py").read_text())
    imported = [
        n.module
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom)
        and any(a.name == "suppress_http_instrumentation" for a in n.names)
    ]
    assert imported == ["opentelemetry.instrumentation.utils"]
    withs = [
        ast.unparse(item.context_expr)
        for n in ast.walk(tree)
        if isinstance(n, ast.With | ast.AsyncWith)
        for item in n.items
    ]
    assert "suppress_http_instrumentation()" in withs
    fetcher = ast.parse((ROOT / "web_fetcher.py").read_text())
    assert not [
        n.lineno
        for n in ast.walk(fetcher)
        if isinstance(n, ast.Attribute)
        and n.attr in {"stream", "send", "get", "request"}
        and ast.unparse(n.value).endswith("client")
    ], "the fetcher app fetches through page_fetcher only"
