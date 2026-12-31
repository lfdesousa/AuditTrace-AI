"""FastAPI application factory for audittrace-server."""

import asyncio
from contextlib import asynccontextmanager
from logging import getLogger
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from audittrace import telemetry
from audittrace.config import get_settings
from audittrace.db.rls import install_rls_listener
from audittrace.dependencies import (
    get_postgres_factory,
    get_session_memory_service,
    register_default_dependencies,
)
from audittrace.logging_config import setup_logging
from audittrace.memory_body_limit_middleware import MemoryBodyLimitMiddleware
from audittrace.routes import (
    admin,
    audit,
    chat,
    context,
    evidence,
    health,
    image_ingest_policy,
    images,
    mcp,
    memory,
    memory_images,
    model_catalogue,
    refusals,
    request_limits_policy,
    session,
    web_search,
    web_search_policy,
)
from audittrace.routes.console_acl import router as console_acl_router
from audittrace.routes.console_agents import router as console_agents_router
from audittrace.routes.console_chat_projects import (
    router as console_chat_projects_router,
)
from audittrace.routes.console_conversation_tags import (
    router as console_conversation_tags_router,
)
from audittrace.routes.console_conversations import (
    router as console_conversations_router,
)
from audittrace.routes.console_files import router as console_files_router
from audittrace.routes.console_presets import router as console_presets_router
from audittrace.routes.console_prompts import router as console_prompts_router
from audittrace.routes.console_tool_favorites import (
    router as console_tool_favorites_router,
)
from audittrace.routes.memory_upload import router as memory_upload_status_router
from audittrace.services.model_catalogue.catalogue import CATALOGUE
from audittrace.services.session_gc_janitor import SessionGCJanitor
from audittrace.services.session_summarizer import SessionSummarizer
from audittrace.trace_id_header import TRACE_ID_HEADER, TraceIdHeaderMiddleware

logger = getLogger(__name__)


def urllib3_set_server_address(span: Any, _instance: Any, request_info: Any) -> None:
    """Back-fill ``server.address`` + ``server.port`` from the request URL.

    The opentelemetry-instrumentation-urllib3 package at 0.62b0 emits
    ``http.url`` / ``url.full`` on client spans but does NOT set
    ``server.address`` or ``net.peer.name`` in either HTTP semconv
    opt-in mode. Without one of those, Tempo's service-graph processor
    cannot materialise a peer node for MinIO traffic (the ``minio``
    Python SDK uses urllib3 directly).

    Wired as the ``request_hook`` callback on
    ``URLLib3Instrumentor().instrument(...)`` during lifespan setup.
    Must never raise — logging a failure would be noise on every
    outbound request and OTel swallows exceptions here anyway. See
    ADR-029 for the full rationale.
    """
    if span is None or not span.is_recording():
        return
    try:
        parsed = urlparse(request_info.url)
        if parsed.hostname:
            span.set_attribute("server.address", parsed.hostname)
        if parsed.port:
            span.set_attribute("server.port", parsed.port)
    except Exception:  # pragma: no cover - hook must never raise
        pass


def _build_httpx_peer_service_map(settings: Any) -> dict[int, str]:
    """Build a ``{port: peer.service}`` map from the configured LLM URLs.

    Returns the port → service-name mapping used by ``httpx_set_peer_service``
    to disambiguate the three llama-server endpoints on a shared host.
    The map is derived from settings so re-pointing ``AUDITTRACE_*_URL`` at a
    different port updates the service-graph label for free.
    """
    mapping: dict[int, str] = {}
    for attr, name in (
        ("llama_url", "qwen-chat-llm"),
        ("embed_url", "nomic-embed-server"),
        ("summarizer_url", "mistral-summariser-llm"),
        ("langfuse_host", "langfuse"),
    ):
        raw = getattr(settings, attr, None)
        if not raw:
            continue
        try:
            port = urlparse(raw).port
        except Exception:  # pragma: no cover - defensive
            port = None
        if port is not None:
            mapping[port] = name
    return mapping


def _apply_peer_service(
    span: Any, request_info: Any, peer_service_by_port: dict[int, str]
) -> None:
    """Shared peer.service logic used by both sync and async hooks."""
    if span is None or not span.is_recording():
        return
    try:
        parsed = urlparse(str(request_info.url))
        if parsed.port is None:
            return
        name = peer_service_by_port.get(parsed.port)
        if name is not None:
            span.set_attribute("peer.service", name)
    except Exception:  # pragma: no cover - hook must never raise
        pass


def make_httpx_peer_service_hook(
    peer_service_by_port: dict[int, str],
) -> Any:
    """Closure factory for the sync httpx ``request_hook``.

    Tempo's service-graph processor collapses every HTTP outbound to a
    shared hostname into a single edge. On a single-host deployment all
    three llama-servers live under ``host.docker.internal`` and the
    default service graph shows one lumped edge per host. Setting
    ``peer.service`` explicitly per destination splits that into three
    semantic edges (``qwen-chat-llm``, ``nomic-embed-server``,
    ``mistral-summariser-llm``). Tempo reads ``peer.service`` ahead of
    ``server.address`` when it is present. Requests to destinations not
    in the map fall back to ``server.address``.
    """

    def _hook(span: Any, request_info: Any) -> None:
        _apply_peer_service(span, request_info, peer_service_by_port)

    return _hook


def make_httpx_async_peer_service_hook(
    peer_service_by_port: dict[int, str],
) -> Any:
    """Async counterpart for ``httpx.AsyncClient`` outbound calls.

    The ``opentelemetry-instrumentation-httpx`` package discriminates
    between sync (``Client``) and async (``AsyncClient``) hooks by
    coroutine-function check (``iscoroutinefunction``). A sync hook
    passed as ``async_request_hook`` is silently dropped — which is how
    the Mistral summariser's outbound spans went unlabelled on the
    first wiring pass. This factory returns a coroutine function with
    the same body so both transports emit ``peer.service``.
    """

    async def _hook(span: Any, request_info: Any) -> None:
        _apply_peer_service(span, request_info, peer_service_by_port)

    return _hook


async def _connect_scan_amqp_or_degrade(client: Any) -> bool:
    """Eagerly open the scan-pipeline AMQP connection, failing OPEN.

    The memory-server's core value (recall + memory) needs neither the
    broker nor the scan pipeline, so an unreachable RabbitMQ at startup
    MUST NOT crash the lifespan (#384 WS3, invariant I2). On a cold
    reboot the broker is often not AMQP-ready inside
    ``ScanAmqpClient``'s connect budget; the client then raises
    ``RuntimeError("scan_amqp.connect failed after N attempts …")``.

    Returns ``True`` when the eager connect succeeded, ``False`` when the
    budget was exhausted and we degrade to lazy — the publisher and both
    consumers self-connect in their own ``run()`` loops once RabbitMQ is
    up, with zero operator touch. Only the "connect failed after N
    attempts" RuntimeError is swallowed; any other error (e.g. a genuine
    misconfiguration) propagates so it still fails loudly.
    """
    try:
        await client.ensure_connected()
    except RuntimeError as exc:
        if "connect failed after" not in str(exc):
            raise
        logger.warning(
            "scan_amqp.eager_connect_degraded_to_lazy",
            extra={"reason": str(exc)},
        )
        return False
    return True


async def _bootstrap_scan_pipeline(app: FastAPI, settings: Any) -> Any:
    """Start the ADR-048 scan-request pipeline, failing OPEN on a broker
    that is not reachable at startup (#384 WS3).

    Construction of ``ScanAmqpClient`` is cheap/sync (no broker I/O); it
    is registered for cleanup and only THEN eagerly connected via
    ``_connect_scan_amqp_or_degrade`` (which degrades to lazy instead of
    raising). The publisher, janitor, and both consumers are created
    regardless of the eager-connect outcome — each self-connects in its
    own ``run()`` loop, so the pipeline attaches with zero operator touch
    once the broker is up. ``app.state.scan_queue`` is always set so the
    ``/memory/upload`` route handler can enqueue immediately.

    SPEC #387 Phase 1 additionally starts ``IndexWorker`` + ``IndexJanitor``
    here — the place→index leg of the pipeline, one hop after
    place→publish. ``ScanVerdictConsumer`` is wired with the new
    ``index_queue`` so a ``scanned_clean`` verdict enqueues an
    auto-index request with zero operator touch (closes GAP-1).

    Returns the ``AsyncExitStack`` owning broker-close + task-cancel, to
    be unwound on shutdown.
    """
    import contextlib  # noqa: PLC0415 — local to keep import surface tight

    from audittrace.services.image_wiring import (  # noqa: PLC0415
        build_image_services,
    )
    from audittrace.services.index_janitor import IndexJanitor  # noqa: PLC0415
    from audittrace.services.index_worker import (  # noqa: PLC0415
        IndexRequestEnvelope,
        IndexWorker,
    )
    from audittrace.services.scan_amqp_client import ScanAmqpClient  # noqa: PLC0415
    from audittrace.services.scan_audit_consumer import (  # noqa: PLC0415
        ScanAuditConsumer,
    )
    from audittrace.services.scan_request_janitor import (  # noqa: PLC0415
        ScanRequestJanitor,
    )
    from audittrace.services.scan_request_publisher import (  # noqa: PLC0415
        ScanRequestEnvelope,
        ScanRequestPublisher,
    )
    from audittrace.services.scan_verdict_consumer import (  # noqa: PLC0415
        ScanVerdictConsumer,
    )

    stack = contextlib.AsyncExitStack()
    # Construct (cheap, no I/O) → register cleanup → THEN eager-connect.
    # Separating construction from ``ensure_connected`` is what lets the
    # connect fail OPEN while the client is still registered for aclose
    # and still available to the publisher for lazy self-connect.
    scan_amqp_client = ScanAmqpClient(settings)
    stack.push_async_callback(scan_amqp_client.aclose)
    await _connect_scan_amqp_or_degrade(scan_amqp_client)

    scan_queue: asyncio.Queue[ScanRequestEnvelope] = asyncio.Queue(maxsize=10000)
    scan_session_factory = get_postgres_factory().get_session_factory()
    scan_publisher_task = asyncio.create_task(
        ScanRequestPublisher(
            amqp_client=scan_amqp_client,
            queue=scan_queue,
            session_factory=scan_session_factory,
        ).run(),
        name="scan-request-publisher",
    )
    scan_janitor_task = asyncio.create_task(
        ScanRequestJanitor(
            settings=settings,
            session_factory=scan_session_factory,
            queue=scan_queue,
        ).run(),
        name="scan-request-janitor",
    )
    # ─── SPEC #387 Phase 1 — auto-index outbox (WU-1/WU-2/WU-3) ───────────
    # One hop after the scan outbox: ``IndexWorker`` drains the queue
    # ``ScanVerdictConsumer`` feeds on every ``scanned_clean`` verdict
    # (WU-1 wiring — passed as ``index_queue=`` below); ``IndexJanitor``
    # re-drives any ``indexed_at_ms IS NULL`` row past the grace window.
    # Same supervised create_task + AsyncExitStack-cancel shape as the
    # scan pipeline above, gated by the same ``scan_pipeline_enabled``
    # flag (indexing only matters once the scan pipeline is active).
    index_queue: asyncio.Queue[IndexRequestEnvelope] = asyncio.Queue(maxsize=10000)
    index_worker_task = asyncio.create_task(
        IndexWorker(
            settings=settings,
            session_factory=scan_session_factory,
            queue=index_queue,
        ).run(),
        name="index-worker",
    )
    index_janitor_task = asyncio.create_task(
        IndexJanitor(
            settings=settings,
            session_factory=scan_session_factory,
            queue=index_queue,
        ).run(),
        name="index-janitor",
    )

    image_applier, image_janitor = build_image_services(settings, scan_session_factory)
    image_janitor_task = asyncio.create_task(
        image_janitor.run(), name="image-staging-janitor"
    )
    verdict_consumer = ScanVerdictConsumer(
        settings=settings,
        session_factory=scan_session_factory,
        index_queue=index_queue,
        images=image_applier,
    )
    stack.push_async_callback(verdict_consumer.aclose)
    audit_consumer = ScanAuditConsumer(
        settings=settings, session_factory=scan_session_factory
    )
    stack.push_async_callback(audit_consumer.aclose)
    scan_verdict_task = asyncio.create_task(
        verdict_consumer.run(), name="scan-verdict-consumer"
    )
    scan_audit_task = asyncio.create_task(
        audit_consumer.run(), name="scan-audit-consumer"
    )

    async def _cancel_scan_tasks() -> None:
        tasks = (
            scan_publisher_task,
            scan_janitor_task,
            scan_verdict_task,
            scan_audit_task,
            index_worker_task,
            index_janitor_task,
            image_janitor_task,
        )
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(t, timeout=5.0)

    stack.push_async_callback(_cancel_scan_tasks)
    # Stash on app.state so the route handler reaches the queue.
    app.state.scan_queue = scan_queue
    logger.info(
        "Scan-request pipeline scheduled — exchange=%s routing_key=%s "
        "(publisher + janitor + verdict-consumer + audit-consumer + "
        "index-worker + index-janitor)",
        settings.scan_request_exchange,
        settings.scan_request_routing_key,
    )
    return stack


def _maybe_start_session_gc_janitor(
    settings: Any, service: Any
) -> asyncio.Task[None] | None:
    """Schedule ``SessionGCJanitor.run()`` iff ``settings.session_gc_enabled``
    (WU-6 Part A) AND a real database is configured, else return ``None``.
    Extracted from ``lifespan`` as a small, pure-ish function — unlike the
    ``scan_pipeline_enabled`` / ``summarizer_enabled`` gates above (each
    entangled with broker connections, dedicated Postgres factories, or
    other lifespan-only setup that make them ``# pragma: no cover — live-
    startup path``), this gate's ONLY inputs are ``settings`` + an
    already-constructed ``SessionMemoryService`` — decoupled enough from
    the rest of lifespan startup to be exercised directly by a fast async
    unit test (see
    ``tests/test_session_gc_janitor.py::TestMaybeStartSessionGcJanitor``).

    The ``settings.database_url`` half of the gate mirrors
    ``summarizer_enabled and summarizer_db_url`` above exactly (both
    default-True flags that additionally require a REAL Postgres to be
    configured before actually scheduling their task) — it is what keeps
    this janitor dormant in the unit-test suite's ``AUDITTRACE_ENV=test``
    default (``database_url`` is ``None`` there), which matters because
    the test suite's ``InMemoryPostgresFactory`` (aiosqlite) engine is
    NOT safe to touch from two different event loops at once: the
    ``TestClient`` lifespan runs on its own anyio-portal thread/loop,
    while async test bodies run on pytest-asyncio's loop, and aiosqlite's
    background-thread bridge is loop-bound — confirmed live (a bare
    ``AUDITTRACE_SESSION_GC_ENABLED=true`` default with no DB-configured
    gate deadlocked ``tests/test_routes.py::test_list_interactions_
    returns_seeded_rows`` the instant this janitor's first sweep ran on
    the portal loop while the test seeded a row on its own loop).

    This is the exact guard spec §2.5 guard 4 names: neuter the ``if``
    check below (schedule the task unconditionally) and
    ``test_does_not_start_when_disabled`` goes RED.
    """
    if not settings.session_gc_enabled or not settings.database_url:
        logger.info(
            "Session GC janitor NOT started (enabled=%s, db=%s)",
            settings.session_gc_enabled,
            "yes" if settings.database_url else "no",
        )
        return None
    task = asyncio.create_task(
        SessionGCJanitor(settings=settings, service=service).run(),
        name="session-gc-janitor",
    )
    logger.info(
        "Session GC janitor scheduled — interval=%ds retention=%dh",
        settings.session_gc_interval_seconds,
        settings.session_retention_hours,
    )
    return task


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    """Application lifespan handler - startup and shutdown."""
    settings = get_settings()
    setup_logging(level=settings.log_level, structured=(settings.log_format == "json"))

    telemetry.init_telemetry(
        service_name=settings.otel_service_name,
        otlp_endpoint=settings.otlp_endpoint,
        tracing_enabled=settings.tracing_enabled,
        metrics_enabled=settings.metrics_enabled,
    )

    # Auto-instrument outbound I/O AFTER init_telemetry so the
    # instrumentors bind their closures to the concrete TracerProvider
    # that Langfuse just installed as global — not the earlier
    # ProxyTracerProvider. Spans then fan out to both Tempo (via our
    # OTLP processor attached in init_telemetry) and Langfuse.
    # SQLAlchemy is instrumented per-engine in db/postgres.py (every engine
    # via the chokepoint registry) so query spans (SELECT/INSERT) are
    # emitted; a global instrument() here is measured connect-only.
    # Every attach below goes through telemetry.attach_instrumentor
    # (SQLALCHEMY-SPANS): a declined instrumentor is an ERROR + metric and,
    # under instrumentation_strict (default), stops startup - it is no
    # longer swallowed. ``disabled`` (tracing_enabled false) never raises.
    # No caller-side tracing gate (SQLALCHEMY-SPANS-FU1 A4): the chokepoint owns
    # the ``disabled`` outcome, so with tracing off all three still report it
    # (log + metric) and none instruments. The imports and the peer-service map
    # below are side-effect free.
    from opentelemetry import trace
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor

    tp = trace.get_tracer_provider()
    peer_service_map = _build_httpx_peer_service_map(settings)
    httpx_result = telemetry.attach_instrumentor(
        "HTTPXClientInstrumentor",
        HTTPXClientInstrumentor(),
        enabled=settings.tracing_enabled,
        strict=settings.instrumentation_strict,
        tracer_provider=tp,
        request_hook=make_httpx_peer_service_hook(peer_service_map),
        async_request_hook=make_httpx_async_peer_service_hook(peer_service_map),
    )
    urllib3_result = telemetry.attach_instrumentor(
        "URLLib3Instrumentor",
        URLLib3Instrumentor(),
        enabled=settings.tracing_enabled,
        strict=settings.instrumentation_strict,
        tracer_provider=tp,
        request_hook=urllib3_set_server_address,
    )
    redis_result = telemetry.attach_instrumentor(
        "RedisInstrumentor",
        RedisInstrumentor(),
        enabled=settings.tracing_enabled,
        strict=settings.instrumentation_strict,
        tracer_provider=tp,
    )
    logger.info(
        "OTel outbound instrumentation: httpx=%s urllib3=%s redis=%s (peer.service map=%s)",
        httpx_result.value,
        urllib3_result.value,
        redis_result.value,
        peer_service_map,
    )

    # Register DI container with all services (ADR-020)
    register_default_dependencies(settings)

    # Install the Phase 4 RLS after_begin listener so every DB
    # transaction pushes app.current_user_id into Postgres for RLS
    # evaluation. Idempotent and a no-op on SQLite (tests).
    install_rls_listener()

    logger.info("Starting audittrace-server v0.3.1")
    logger.info("LLM URL: %s", settings.llama_url)
    logger.info("ChromaDB URL: %s", settings.chroma_url)
    logger.info("Auth enabled: %s", settings.auth_enabled)
    logger.info("Log level: %s", settings.log_level)
    logger.info(
        "OTel: service=%s export=%s",
        settings.otel_service_name,
        settings.otlp_endpoint or "disabled",
    )

    # ADR-030 Part 2 — background session summariser. Started here so
    # it shares the FastAPI event loop and is cancelled cleanly on
    # shutdown. Guarded by ``summarizer_enabled`` so operators can
    # disable without removing settings. Exercised via live stack
    # spin-up, not pytest (the summariser itself is unit-tested in
    # test_session_summarizer.py).
    #
    # The summariser uses a DEDICATED Postgres factory when
    # ``summarizer_postgres_url`` is set, built with the owner-role
    # credentials so ``SET LOCAL row_security = off`` in the
    # eligibility txn actually bypasses RLS for the cross-user read.
    # Without a dedicated URL (tests, single-tenant dev), falls back
    # to the main factory — RLS is then the caller's problem.
    summarizer_task: asyncio.Task[None] | None = None
    # asyncpg-normalised (config.summarizer_database_url) — URLPostgresFactory
    # builds an async engine, which rejects a raw psycopg2 URL.
    summarizer_db_url = settings.summarizer_database_url
    if (
        settings.summarizer_enabled and summarizer_db_url
    ):  # pragma: no cover - live-startup path
        if (
            settings.summarizer_postgres_url
            and settings.summarizer_postgres_url != settings.database_url
        ):
            from audittrace.db.postgres import URLPostgresFactory

            summarizer_factory = URLPostgresFactory(summarizer_db_url, pool_size=2)
            summarizer_session_factory = summarizer_factory.get_session_factory()
            logger.info("Session summariser: using dedicated owner-role connection")
        else:
            summarizer_session_factory = get_postgres_factory().get_session_factory()
            logger.info(
                "Session summariser: sharing main Postgres factory (RLS bypass may not apply)"
            )
        summarizer = SessionSummarizer(
            settings=settings,
            session_factory=summarizer_session_factory,
        )
        summarizer_task = asyncio.create_task(
            summarizer.run(), name="session-summarizer"
        )
        logger.info(
            "Session summariser scheduled — idle=%dm interval=%dm",
            settings.summarizer_idle_minutes,
            settings.summarizer_interval_minutes,
        )
    else:
        logger.info(
            "Session summariser NOT started (enabled=%s, db=%s)",
            settings.summarizer_enabled,
            "yes" if settings.summarizer_database_url else "no",
        )

    # ADR-046 — async chat-completion persistence consumer worker.
    # Per-pod background task; multi-pod-safe via Redis consumer groups.
    # Gated by ``async_persist_enabled`` so the worker is dormant until
    # the chart values opt in (default off until live evidence captured).
    async_persist_task: asyncio.Task[None] | None = None
    if settings.async_persist_enabled:  # pragma: no cover - live-startup path
        from audittrace.routes.chat import (
            _flush_pending_tool_calls,
            _persist_interaction,
        )
        from audittrace.services.async_persist import (
            AsyncPersistConsumer,
            get_async_persist_redis,
        )

        async_persist_consumer = AsyncPersistConsumer(
            settings=settings,
            persist_callable=_persist_interaction,
            flush_tool_calls_callable=_flush_pending_tool_calls,
            redis=get_async_persist_redis(),
        )
        async_persist_task = asyncio.create_task(
            async_persist_consumer.run(), name="async-persist-consumer"
        )
        logger.info(
            "Async-persist consumer scheduled — group=%s consumer=%s stream=%s",
            settings.async_persist_group,
            async_persist_consumer.consumer_name,
            settings.async_persist_stream,
        )
    else:
        logger.info("Async-persist consumer NOT started (async_persist_enabled=False)")

    # ─── WU-6 (Sovereign-Attach EPIC, Part A) — session-memory GC janitor ─
    # Per-pod background task, same simple flag-gated shape as the
    # summariser/async-persist tasks above (not tied to
    # ``scan_pipeline_enabled`` — the session layer has nothing to do with
    # the scan/index outbox). The gate itself is extracted into
    # ``_maybe_start_session_gc_janitor`` (below) so it is directly
    # pytest-unit-testable without mocking the rest of lifespan's startup
    # sequence (ChromaDB/MinIO/telemetry init) — the non-vacuity guard
    # spec §2.5 guard 4 names: neuter that helper's ``if`` check to always
    # schedule the task and ``test_does_not_start_when_disabled`` goes RED.
    session_gc_task = _maybe_start_session_gc_janitor(
        settings, get_session_memory_service()
    )

    # ─── ADR-048 PR-B3 — scan-request producer + janitor ──────────────
    # Background tasks owning the Hohpe outbox. The route handler
    # in routes/memory.py only enqueues; these two drain the queue
    # and re-poll the manifest for orphan rows. Gated by
    # ``scan_pipeline_enabled`` so dev / unit tests don't need a
    # broker. The whole subsystem is composed via AsyncExitStack so
    # broker close + task cancel run deterministically on shutdown
    # (Danjou §1 — "the unwind contract").
    import contextlib  # noqa: PLC0415 — local to keep import surface tight

    scan_pipeline_stack: contextlib.AsyncExitStack | None = None
    if settings.scan_pipeline_enabled:  # pragma: no cover — live-startup path
        # ``_bootstrap_scan_pipeline`` fails OPEN on an unreachable broker
        # (#384 WS3): it degrades the eager AMQP connect to lazy instead
        # of raising, so the audit plane still starts and serves recall
        # while RabbitMQ is down. The tasks self-connect once it is up.
        scan_pipeline_stack = await _bootstrap_scan_pipeline(app, settings)
    else:
        app.state.scan_queue = None
        logger.info("Scan-request pipeline NOT started (scan_pipeline_enabled=False)")

    # IMAGES-AUDITED: ONE keep-alive client for every image upstream (PYTHON-ENGINEERING
    # section 2), built here (not at import: it binds to the running loop) and closed
    # below. The timeout is set per request from ``images_upstream_timeout_s``.
    async with (
        # I3 MODEL CATALOGUE: ONE task refreshes it at the request-limits policy's
        # model_catalogue_refresh_seconds, with or without traffic; it is cancelled here
        # at shutdown. Switched off: the task does not run.
        CATALOGUE.running()
        if settings.model_catalogue_enabled
        else contextlib.nullcontext(),
        httpx.AsyncClient(follow_redirects=False) as images_client,
        # B6 WEB-SEARCH-AUDITED: the shared client of the search provider (and of in-process
        # page reads). It never follows a redirect: every hop is validated by the fetch path.
        httpx.AsyncClient(follow_redirects=False) as web_search_client,
    ):
        app.state.images_client = images_client
        app.state.web_search_client = web_search_client
        app.state.web_search_page_fetcher = None
        yield
        page_fetcher = app.state.web_search_page_fetcher
        if page_fetcher is not None:
            await page_fetcher.aclose()

    logger.info("Shutting down audittrace-server")
    if summarizer_task is not None:  # pragma: no cover - paired with startup
        summarizer_task.cancel()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(summarizer_task, timeout=5.0)
    if async_persist_task is not None:  # pragma: no cover - paired with startup
        async_persist_task.cancel()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(async_persist_task, timeout=5.0)
    if session_gc_task is not None:  # pragma: no cover - paired with startup
        session_gc_task.cancel()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(session_gc_task, timeout=5.0)
    if scan_pipeline_stack is not None:  # pragma: no cover - paired with startup
        await scan_pipeline_stack.aclose()
    telemetry.shutdown()


def _resolve_version() -> str:
    """Read the package version from installed metadata.

    Tries ``audittrace-ai`` (the pyproject ``project.name``); falls back
    to a constant when running from a source tree without
    an editable install. The constant tracks the latest release tag.
    """
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("audittrace-ai")
    except (PackageNotFoundError, ImportError):  # pragma: no cover - dev path
        # ADR-055 §1 — no hardcoded version literal. Returning
        # "unknown" surfaces the dev-tree state (running outside of
        # ``pip install``) instead of pretending to be a release the
        # developer hasn't actually built. Production images install
        # the package via the Dockerfile builder stage so this branch
        # only fires during local source-tree runs.
        return "unknown"


# Tag descriptions populate the Swagger UI sidebar. Keep one paragraph
# per tag — ``description`` is rendered as Markdown.
OPENAPI_TAGS: list[dict[str, str]] = [
    {
        "name": "chat",
        "description": (
            "OpenAI-compatible chat completions proxy. The default POST shape "
            "is intentionally permissive (raw dict pass-through) per ADR-024 "
            "to preserve unknown tool-calling fields. Memory augmentation is "
            "merged into the system message; an opt-in ``X-Persist-Mode: async`` "
            "header (ADR-046) routes the audit-row write through Redis Streams "
            "instead of the synchronous Postgres write on the response path."
        ),
    },
    {
        "name": "context",
        "description": (
            "Build the augmented system context across the four per-user "
            "memory layers (episodic, procedural, conversational, semantic) "
            "without going through chat completions — this is the "
            "``memory_mode=inject`` aggregator (ADR-025) and does NOT include "
            "Layer 5, the Shared Corpus (production runs "
            "``memory_mode=tools``, where recall — including Layer 5 — happens "
            "via the ``recall_*`` tools inside the chat-completions tool-call "
            "loop instead; see the top-level API description). Used by the "
            "webui memory tab and by external agents that want to inspect "
            "what would be injected."
        ),
    },
    {
        "name": "memory",
        "description": (
            "Backoffice CRUD over the five-layer memory model (ADR-062) — "
            "this is the operator/audit management surface, NOT where LLM "
            "recall happens (see the top-level API description for that). "
            "Episodic = ADRs, Procedural = skill files, Conversational = "
            "past sessions (read-only), Semantic = ChromaDB-backed RAG. "
            "Layers 1-4 are designed per-user-isolated (episodic/procedural "
            "S3-tier wiring + semantic per-user source vectors ship in ADR-062 "
            "Phase B; conversational RLS and semantic recall filtering are "
            "already live). ``POST /memory/index`` bulk-rebuilds Layer 5 (the "
            "Shared Corpus — decisions/skills/semantic collections) and is "
            "admin-only. Every operation here — read, list, write, delete — "
            "emits a first-class audit row (``event_class=memory_access``, "
            "``GET /interactions``), owner-scoped and trace-linked (ADR-062 "
            "§5). Deletes default to soft-delete (manifest tombstone, the "
            "authoritative + recoverable + recall-honoured state for corpus "
            "content per ADR-062 §6); ``?hard=true`` additionally purges the "
            "underlying S3 object / ChromaDB vector and requires "
            "``audittrace:admin``. Each write is scoped to the caller's "
            "Keycloak ``sub`` and gated by RLS at the Postgres + ChromaDB "
            "layers."
        ),
    },
    {
        "name": "session",
        "description": (
            "Save + summarise full chat sessions for replay and audit. Used "
            "by the OpenCode bridge to land long-running conversations into "
            "the conversational layer."
        ),
    },
    {
        "name": "audit",
        "description": (
            "Read-only audit endpoints: ``/interactions`` returns every "
            "chat-completion row with token counts, status, failure-class, "
            "and trace_id; ``/sessions`` aggregates them by session. "
            "EU-AI-Act Article 12 compliance hook."
        ),
    },
    {
        "name": "health",
        "description": (
            "Kubernetes-grade liveness + metrics endpoints. ``/health`` "
            "surfaces the summariser ctx-window and async-persist runtime "
            "state alongside the standard component checks."
        ),
    },
    {
        "name": "mcp",
        "description": (
            "ADR-063 Phase 1 — the read/recall memory tools exposed over a "
            "standard MCP transport (streamable-HTTP, JSON-RPC 2.0 on "
            "``POST /mcp``) so any MCP-speaking agent can use the audited "
            "tool backend without giving up the audit trail. Purely "
            "additive to ``/v1/chat/completions``. Every ``tools/call`` is "
            "authorized per-tool against the caller's Keycloak scopes, "
            "executed under the caller's isolated RLS context, and recorded "
            "through the SAME tamper-evident audit path the chat tool loop "
            "uses (ADR-037/058) — one interaction + one tool_calls row per "
            "call. No write/curation tools are ever listed or callable "
            "here, regardless of caller privilege; later phases add those "
            "under operator-tier scopes."
        ),
    },
]


def create_app() -> FastAPI:
    """Create and configure FastAPI application.

    Import-time side effect (SQLALCHEMY-SPANS-FU1 A5): ``app = create_app()``
    runs at import, before any lifespan, so this configures the root logger
    (stdout handler, configured level) first - 12-factor "configure logging
    once at startup" (PYTHON-ENGINEERING section 7). Without it the attach
    outcome logged below, at INFO, is dropped under uvicorn (root at WARNING,
    no handler). ``setup_logging`` is idempotent; the lifespan call stays.
    """
    _settings = get_settings()
    setup_logging(
        level=_settings.log_level, structured=(_settings.log_format == "json")
    )
    app = FastAPI(
        title="AuditTrace-AI",
        description=(
            "EU-AI-Act-aligned audit trail for LLM workloads. "
            "OpenAI-compatible ``/v1/chat/completions`` proxy over a five-layer "
            "memory model (ADR-062): four per-user-isolated layers — episodic, "
            "procedural, conversational, semantic — plus Layer 5, the Shared "
            "Corpus (org-wide knowledge, shared-read, operator/curator-tier "
            "write). Keycloak-delegated identity, Postgres RLS per-user "
            "isolation, opt-in Redis-Streams async persistence (ADR-046), and "
            "a first-class audit event on every memory read/list/write/delete "
            "(ADR-062 §5 — ``event_class=memory_access`` on ``GET "
            "/interactions``).\n\n"
            "Recall (the LLM reading its own memory) happens through the "
            "``recall_*`` tools inside the ``/v1/chat/completions`` tool-call "
            "loop (ADR-025) and through ``POST /context`` (the legacy "
            "``inject``-mode aggregator) — NOT through the ``memory`` tag's "
            "backoffice CRUD endpoints, which are the operator/audit surface "
            "for managing memory content directly.\n\n"
            "See ``docs/architecture/`` for C4 + sequence diagrams; the ADR set "
            "(014–062) is the source of truth for design decisions."
        ),
        version=_resolve_version(),
        openapi_tags=OPENAPI_TAGS,
        lifespan=lifespan,
        # WP-1: FastAPI 0.162 ships native OTel (tracing/metrics/logs/operation
        # spans). Ours is the contrib FastAPIInstrumentor behind
        # attach_instrumentor + install_trace_context_policy (TRACEPARENT-TRUST);
        # native telemetry stays OFF (whole-config equality, pinned by
        # tests/test_fastapi_native_telemetry_off.py).
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )

    # CORS — required by the minimalist webui (ADR-042 reference impl)
    # and any first-party SPA that's not behind a same-origin BFF. Allowed
    # origins come from settings.cors_origins (env: AUDITTRACE_CORS_ORIGINS).
    # Empty list disables CORS entirely (production-safe default for BFF
    # deployments). Auth header + content-type are explicitly listed so
    # preflight passes for `Authorization: Bearer ...` requests.
    cors_origins = get_settings().cors_origins
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-Project",
                "X-Memory-Mode",
                "X-Thinking",
                "X-Async",
                # Added 2026-05-16 — consumed by chat.py:_detect_source
                # to identify browser clients (webui SPA, future
                # LibreChat) that no UA marker would catch. Without
                # CORS allow-list, the browser preflight fails before
                # the SPA can send the header — TypeError NetworkError.
                "X-Source",
            ],
            expose_headers=[TRACE_ID_HEADER],
        )

    # A memory write request over its ceiling is refused before its body is
    # spooled or parsed. Registered before the trace-id middleware, which is
    # therefore outer to it and stamps the 413 too.
    app.add_middleware(MemoryBodyLimitMiddleware)

    # X-TRACE-ID-HEADER: every response carries the request's server-span trace
    # id. Registered AFTER the CORS block (add_middleware is outer-last), so it
    # is outer to CORS and stamps preflight responses; unconditional because it
    # does not depend on cors_origins. The unhandled-500 response bypasses user
    # middleware, so ``unhandled_exception_handler`` stamps its own.
    app.add_middleware(TraceIdHeaderMiddleware)

    app.include_router(chat.router, prefix="/v1", tags=["chat"])
    app.include_router(images.router, prefix="/v1", tags=["images"])
    app.include_router(web_search.router, prefix="/v1", tags=["web-search"])
    app.include_router(context.router, tags=["context"])
    app.include_router(audit.router, tags=["audit"])
    app.include_router(evidence.router, tags=["audit"])
    if _settings.refusal_ingest_writer:
        # Mounted only with its writer named: otherwise the route does not
        # exist (404, absent from the OpenAPI document).
        app.include_router(refusals.router, tags=["audit"])
    app.include_router(session.router, prefix="/session", tags=["session"])
    app.include_router(memory.router, prefix="/memory", tags=["memory"])
    # IR-1 — image intake, the owner's row read, and the operator's policy route.
    app.include_router(memory_images.router, prefix="/memory", tags=["memory"])
    app.include_router(image_ingest_policy.router, prefix="/system", tags=["system"])
    app.include_router(request_limits_policy.router, prefix="/system", tags=["system"])
    if _settings.request_limits_reader:
        app.include_router(request_limits_policy.effective_router, tags=["system"])
    # ADR-048 PR-B3 — GET /memory/upload/status?scan_id=...
    # Owns its own prefix `/memory/upload` (sibling to memory.router's
    # `/memory`), so it adds the status endpoint without forcing the
    # upload-POST surface to fork.
    app.include_router(memory_upload_status_router, tags=["memory"])
    # WU-1 (MongoDB-elimination EPIC) — the console-conversations store's
    # REST surface (create/list/get/delete/messages), RLS-isolated by
    # the caller's token sub. Additive-only, distinct from /memory/*.
    app.include_router(
        console_conversations_router,
        prefix="/console/conversations",
        tags=["console-conversations"],
    )
    # WU-presets (MongoDB-elimination EPIC) — the console-presets store's
    # REST surface (create/list/get/delete), RLS-isolated by the
    # caller's token sub. Additive-only, distinct from /memory/* and
    # /console/conversations.
    app.include_router(
        console_presets_router,
        prefix="/console/presets",
        tags=["console-presets"],
    )
    # WU-prompts (MongoDB-elimination EPIC) — the console-prompts
    # store's REST surface (group CRUD + nested versions/production),
    # RLS-isolated by the caller's token sub. Additive-only, distinct
    # from /memory/*, /console/conversations, and /console/presets.
    app.include_router(
        console_prompts_router,
        prefix="/console/prompts",
        tags=["console-prompts"],
    )
    # Chat-Projects domain (MongoDB-elimination EPIC) — the console-
    # chat-projects store's REST surface (create/list/get/delete),
    # RLS-isolated by the caller's token sub. Additive-only, distinct
    # from /memory/*, /console/conversations, /console/presets, and
    # /console/prompts.
    app.include_router(
        console_chat_projects_router,
        prefix="/console/chat-projects",
        tags=["console-chat-projects"],
    )
    # Files-metadata domain (MongoDB-elimination EPIC) — the
    # console-files store's REST surface (upsert/list/get/delete +
    # batch-get-by-ids), RLS-isolated by the caller's token sub.
    # METADATA ONLY — the file bytes stay in object storage
    # (feedback_storage_always_s3). Additive-only, distinct from
    # /memory/* (including the pre-existing ephemeral-ingest
    # /memory/upload path), /console/conversations, /console/presets,
    # /console/prompts, and /console/chat-projects.
    app.include_router(
        console_files_router,
        prefix="/console/files",
        tags=["console-files"],
    )
    # Agents domain (MongoDB-elimination EPIC) — the console-agents
    # store's REST surface (upsert/list/get/delete + batch-get-by-ids),
    # RLS-isolated by the caller's token sub. Own-agents-only v1
    # (sharing/marketplace out of scope). Additive-only, distinct from
    # every other /console/* mount above.
    app.include_router(
        console_agents_router,
        prefix="/console/agents",
        tags=["console-agents"],
    )
    # Conversation-Tags domain (MongoDB-elimination EPIC) — the
    # console-conversation-tags store's REST surface (upsert/list/get/
    # delete), RLS-isolated by the caller's token sub. Own-tags-only v1.
    # Additive-only, distinct from every other /console/* mount above.
    app.include_router(
        console_conversation_tags_router,
        prefix="/console/conversation-tags",
        tags=["console-conversation-tags"],
    )
    # Tool-Favorites domain (MongoDB-elimination EPIC) — the
    # console-tool-favorites store's REST surface (add/list/remove),
    # RLS-isolated by the caller's token sub. Own-favorites-only v1
    # (sharing/marketplace out of scope), MAX_TOOL_FAVORITES enforced
    # server-side. Additive-only, distinct from every other /console/*
    # mount above.
    app.include_router(
        console_tool_favorites_router,
        prefix="/console/tool-favorites",
        tags=["console-tool-favorites"],
    )
    # Sovereign Authorization Layer EPIC, WU-1 (READ PATH ONLY) — the
    # console-ACL store's REST surface (effective-permissions/has-
    # permission/accessible/public/sole-owned), RLS-isolated. Every
    # answer is scoped to the caller's own resolved principal set (self
    # + public); no write route exists yet (WU-2). Additive-only,
    # distinct from every other /console/* mount above.
    app.include_router(
        console_acl_router,
        prefix="/console/acl",
        tags=["console-acl"],
    )
    # `/system/*` (not `/admin/*`) because Keycloak owns `/admin/*`
    # under the same Istio gateway (templates/istio/virtualservice-
    # keycloak.yaml routes `/admin` to keycloak's REST API). ADR-052
    # §5 — public path is /system/trust-store/*; the Python module
    # stays `routes/admin.py` because semantically these are the
    # operator-admin endpoints.
    app.include_router(admin.router, prefix="/system", tags=["system"])
    app.include_router(web_search_policy.router, prefix="/system", tags=["system"])
    app.include_router(model_catalogue.router, prefix="/system", tags=["system"])
    app.include_router(health.router, tags=["health"])
    # ADR-063 Phase 1 — additive MCP entry-interface. Owns its own path
    # (POST /mcp) alongside /v1/chat/completions, never inside it
    # (feedback_openai_schema_inviolate). Read/recall tools only.
    app.include_router(mcp.router, tags=["mcp"])

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(  # pyright: ignore[reportUnusedFunction]
        request: Request[Any], exc: Exception
    ) -> JSONResponse:
        """Return the ADR-033 3-audience error envelope for unhandled 500s.

        Non-streaming routes only: FastAPI cannot intercept an exception
        raised inside a ``StreamingResponse`` generator after the response
        headers have been sent — the streaming chat path in
        ``routes/chat.py`` handles its own taxonomy.

        The envelope shape is the seed for ADR-033: one payload with
        signal for three audiences (user, operator, engineer). ``trace_id``
        is the pivot that links the 5xx back to Loki / Langfuse / Grafana.
        """
        trace_id_hex = telemetry.current_trace_id_hex()

        logger.exception(
            "Unhandled exception on %s %s (trace_id=%s): %s",
            request.method,
            request.url.path,
            trace_id_hex,
            exc,
        )
        # Envelope is a strict SUPERSET of OpenAI's error shape
        # ``{message, type, param, code}`` so any OpenAI SDK keeps parsing
        # unchanged. AuditTrace-specific keys (``status``,
        # ``operator_hint``, ``trace_id``, ``user_facing_message``) are
        # additive — OpenAI-only readers simply ignore them. See
        # ``feedback_openai_schema_inviolate`` memory; ADR-033 when it
        # lands documents the full contract.
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "message": "An internal error occurred.",
                    "type": "api_error",
                    "param": None,
                    "code": "internal_error",
                    "status": 500,
                    "operator_hint": (
                        "Grep memory-server logs in Loki with this trace_id; "
                        "cross-reference Langfuse observations."
                    ),
                    "trace_id": trace_id_hex,
                    "user_facing_message": ("Something went wrong. Please try again."),
                }
            },
            # X-TRACE-ID-HEADER D3: this response is sent by ServerErrorMiddleware,
            # outside TraceIdHeaderMiddleware, so it carries its own header from
            # the same helper (absent when there is no valid span).
            headers={TRACE_ID_HEADER: trace_id_hex} if trace_id_hex else None,
        )

    # FastAPI instrumentation must run at app-construction time so the
    # patched ``build_middleware_stack`` is in place before uvicorn
    # builds the stack on first request. Outbound instrumentors
    # (HTTPX/SQLAlchemy/Redis) live in the lifespan handler so they
    # bind to the concrete TracerProvider Langfuse installs there.
    #
    # TRACEPARENT-TRUST (C2): the trust policy is a security control, so it
    # installs unconditionally and OUTSIDE the swallowing ``try`` below; an
    # exception propagates and ``create_app()`` fails closed rather than
    # leaving the default propagator adopting caller-chosen parents.
    telemetry.install_trace_context_policy()
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    # Through the chokepoint (SQLALCHEMY-SPANS C5): the dependency range is
    # checked, the outcome is logged + counted, and a refusal is fatal under
    # instrumentation_strict. No swallowing ``try`` any more.
    telemetry.attach_instrumentor(
        "FastAPIInstrumentor",
        FastAPIInstrumentor(),
        app=app,
        server_request_hook=telemetry.inbound_trace_context_hook,
    )

    # Custom OpenAPI generator: emit OR-semantics security scopes for
    # routes whose required scope is dynamic (per-layer). FastAPI's
    # static ``Security(fn, scopes=[...])`` is AND-only — so per-layer
    # routes use ``scopes=[]`` at the decorator level + a runtime
    # check against the parsed ``layer`` query param. This generator
    # rewrites the resulting empty ``security`` block into an OpenAPI
    # 3.x OR-shape (``[{OAuth2: [scopeA]}, {OAuth2: [scopeB]}, ...]``)
    # so the spec accurately reflects "any one of these scopes is
    # sufficient." Reviewers + Bruno-collection consumers see the
    # contract from the spec alone — no need to read prose.
    _wire_per_layer_or_scopes(app)

    return app


# Routes whose required scope is dynamic at runtime (parsed from a
# query param). For each, the OpenAPI spec must declare the *union*
# of acceptable scope grants — no single static decorator can express
# this shape. Listed here so the OpenAPI post-processor below applies
# the rewrite consistently and any new per-layer route is a single-
# line addition rather than a fresh patch.
#
# Format: (HTTP method lowercase, path) → list of scope alternatives.
# Each alternative becomes one OpenAPI security requirement object,
# yielding OR semantics across the list.
_PER_LAYER_OR_SCOPES: dict[tuple[str, str], list[list[str]]] = {
    ("post", "/memory/upload"): [
        ["memory:episodic:write"],
        ["memory:procedural:write"],
        ["audittrace:admin"],
    ],
    # /memory/index has two runtime modes:
    #   - bulk (no ?file=) → audittrace:admin
    #   - single-file (?file=<layer>/<key>) → memory:<layer>:write OR admin
    # Spec declares the union: any of the three is *sufficient* to
    # call the operation; the body branches on ?file= to enforce the
    # narrower bulk-only-admin rule. Documented in the route prose
    # (and tested by tests/test_memory_routes.py::TestIndexAuth).
    ("post", "/memory/index"): [
        ["memory:episodic:write"],
        ["memory:procedural:write"],
        ["audittrace:admin"],
    ],
    # /memory/promote (WU-4, Sovereign-Attach EPIC) — the durable target
    # is a runtime-validated body field (episodic/semantic only, no
    # procedural — see routes/memory_promote.py's frozenset), never
    # session (the source layer is never a valid promote destination).
    ("post", "/memory/promote"): [
        ["memory:episodic:write"],
        ["memory:semantic:write"],
        ["audittrace:admin"],
    ],
}


def _wire_per_layer_or_scopes(app: FastAPI) -> None:
    """Install ``app.openapi`` override that rewrites the ``security``
    block on the routes listed in :data:`_PER_LAYER_OR_SCOPES`.

    The rewrite uses the OAuth2 scheme name FastAPI picks for our
    ``OAuth2PasswordBearer`` instance — looked up dynamically from the
    generated schema rather than hardcoded so a future scheme rename
    does not silently break the rewrite.
    """
    from fastapi.openapi.utils import get_openapi

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
        )
        # Find the OAuth2 scheme name. There is exactly one in our
        # config (``OAuth2PasswordBearer`` / ``OAuth2`` per FastAPI's
        # auto-naming); guard for absence to keep dev-mode (no auth)
        # builds happy.
        sec_schemes: dict[str, Any] = schema.get("components", {}).get(
            "securitySchemes", {}
        )
        oauth2_name = next(
            (
                name
                for name, defn in sec_schemes.items()
                if defn.get("type") == "oauth2"
            ),
            None,
        )
        if oauth2_name is None:
            app.openapi_schema = schema
            return schema
        for (method, path), alternatives in _PER_LAYER_OR_SCOPES.items():
            op = schema.get("paths", {}).get(path, {}).get(method)
            if op is None:
                continue
            op["security"] = [{oauth2_name: scope_list} for scope_list in alternatives]
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


app = create_app()


def main() -> None:  # pragma: no cover
    """Entry point for CLI execution (exercised via the docker entrypoint)."""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "audittrace.server:app",
        host=settings.host,
        port=settings.port,
        workers=settings.workers,
        log_level=settings.log_level.lower(),
        reload=False,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
