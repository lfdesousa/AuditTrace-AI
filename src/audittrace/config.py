import logging
import math
import os
import re
from functools import lru_cache
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from audittrace.services.model_catalogue.ids import MAX_ENTRIES, is_model_id

logger = logging.getLogger(__name__)


def _as_async_url(url: str) -> str:
    """Normalise a SQLAlchemy URL to its async driver (asyncpg / aiosqlite)."""
    if url.startswith("postgresql+psycopg2://"):
        return url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.startswith("sqlite://") and "+aiosqlite" not in url:
        return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    return url


def _as_sync_url(url: str) -> str:
    """Normalise a SQLAlchemy URL to its sync driver (psycopg2 / sqlite).

    Used for Alembic + the RLS oracle test, which run out-of-band of the
    request event loop.
    """
    if url.startswith("postgresql+asyncpg://"):
        return url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    if url.startswith("sqlite+aiosqlite://"):
        return url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    return url


#: A route may name only its own family of variables: without this pin a route could
#: name any variable (a database URL) and send it upstream as a bearer.
_ROUTE_KEY_ENV_RE = re.compile(r"AUDITTRACE_ROUTE_KEY_[A-Z0-9_]{1,48}")


def _check_route_base_url(value: str) -> str:
    """One ``base_url`` rule for both forms of ``model_routes`` (R2, A2-R27).

    http or https, a host, a port in 1-65535, and no credentials, query or fragment. A
    malformed route fails ``Settings()``, so the pod does not start half-configured.
    """
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("base_url must be an http(s) URL with a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("base_url carries credentials, a query or a fragment")
    try:
        port = parts.port  # raises for a port above 65535 or not a number
    except ValueError:
        port = 0  # the library's message would quote the refused text
    if port == 0:
        raise ValueError("base_url port must be a number in 1-65535")
    return value


class ModelRoute(BaseModel):
    """One chat upstream of ``Settings.model_routes`` in its object form.

    ``api_key_env`` NAMES the variable that holds this route's own bearer key; the key
    is never part of the settings value. ``enabled`` is the operator's switch: an off
    route still MATCHES its prefix and is never called (501), and nothing is sent to
    this upstream or to any other. A real boolean only (``"off"``, ``0``, ``"false"``
    and ``null`` are refused).
    """

    # A refused URL may carry credentials: never print the input of an error.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    base_url: str
    api_key_env: str = ""
    enabled: StrictBool = True

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return _check_route_base_url(value)

    @field_validator("api_key_env")
    @classmethod
    def _check_api_key_env(cls, value: str) -> str:
        if value and not _ROUTE_KEY_ENV_RE.fullmatch(value):
            raise ValueError(
                "api_key_env must match AUDITTRACE_ROUTE_KEY_[A-Z0-9_]{1,48}"
            )
        return value


class ImagesRoute(BaseModel):
    """One image upstream of ``Settings.images_routes`` (IMAGES-AUDITED S5).

    ``api_key_env`` NAMES the environment variable that holds the provider key; the key
    itself is never part of the settings value (so it cannot reach a log or a repr).
    A route that names a variable that is unset or empty is not configured: the route
    answers 501 and sends nothing upstream (gate r3 O7).
    """

    model_config = ConfigDict(extra="forbid")

    base_url: str
    api_key_env: str = ""


# #459 WU-459-1: the routing modes this slice accepts. ``acting`` is
# deliberately absent: no scheduling answer exists yet (acting mode is out of
# scope until a later slice), so it must fail at startup, not silently act.
_MEMORY_ROUTING_MODES = frozenset({"off", "shadow"})


# Skip .env loading entirely when AUDITTRACE_ENV=test so a developer's local
# .env (with real credentials) cannot leak into the test suite.
_ENV_FILE: str | None = None if os.environ.get("AUDITTRACE_ENV") == "test" else ".env"


class Settings(BaseSettings):
    """Configuration for audittrace-server using 12-factor principles."""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        env_prefix="AUDITTRACE_",
        case_sensitive=False,
        extra="ignore",
        # A startup error must not print a refused value (URL credentials).
        hide_input_in_errors=True,
    )

    # Environment: "local" (Docker Compose), "production", "test" (mocks — set by conftest)
    env: str = "local"

    # Server configuration
    host: str = "0.0.0.0"
    port: int = 8765
    workers: int = 1
    log_level: str = "INFO"
    log_format: Literal["json", "plain"] = "json"
    """
    Structured-log emission shape. "json" (the default since
    2026-05-16) is the production-correct mode — every log line is a
    single JSON object carrying ``trace_id`` + ``span_id`` + ``service``
    at top level, so Loki's ``{...} | json | trace_id="..."`` selector
    works directly. "plain" is the legacy human-readable mode for
    interactive dev only. The reconstructibility walkthrough
    (docs/reconstructibility-walkthrough.md, Hop 5) hard-depends on
    the "json" shape; flipping this back to "plain" breaks the
    documented operator drill.
    """

    # LLM servers (external, on host machine)
    llama_url: str = "http://host.docker.internal:11435/v1"
    # FLEET-ROUTE (Phase 1): model-field routing for the chat path.
    # Prefix-matched (case-insensitive) against the request `model` by
    # routes/_model_route.py::resolve_chat_upstream; first match wins;
    # no match / empty model → llama_url. Generalises the summarizer_url
    # per-role-upstream precedent below to the interactive chat path —
    # empty dict (the default) byte-preserves today's single-upstream
    # behaviour, so this is safe to ship dark. Populated from env
    # AUDITTRACE_MODEL_ROUTES (JSON object), same mechanism pydantic-
    # settings already uses for AUDITTRACE_KEYCLOAK_ISSUER_EXTRAS /
    # AUDITTRACE_CORS_ORIGINS. Qwen intentionally has NO entry — it is
    # the default fall-through (llama_url above), never a redundant
    # route. FLEET-ROUTE-ENABLE (2026-08-06): the chart computes this
    # to route mistral* through the mesh-addressable `<release>-llm-
    # mistral` Service (--set externalLLM.mistral.enabled=true), e.g.:
    #   {"mistral": "http://audittrace-llm-mistral:11438/v1"}
    # PER-ROUTE UPSTREAM KEY: a value is a URL string (the shared llama key goes to
    # it only when it has ``llama_url``'s origin) or an object
    # ``{"base_url", "api_key_env", "enabled"}`` (``ModelRoute``).
    model_routes: dict[str, str | ModelRoute] = {}

    @field_validator("model_routes")
    @classmethod
    def _check_string_routes(
        cls, value: dict[str, str | ModelRoute]
    ) -> dict[str, str | ModelRoute]:
        for prefix, route in value.items():
            if not prefix:
                raise ValueError("an empty route prefix is not allowed")
            if isinstance(route, str):
                try:
                    _check_route_base_url(route)
                except ValueError as exc:
                    raise ValueError(f"route {prefix!r}: {exc}") from None
        return value

    # I3 RUNTIME MODEL CATALOGUE: off (the default) is the behaviour without it. On,
    # GET /v1/models and the chat route answer from the catalogue object
    # (services/model_catalogue); model_catalogue_seed (first id = default) is in
    # force while there is no object. The models themselves are NEVER settings.
    model_catalogue_enabled: bool = False
    model_catalogue_seed: list[str] = []

    @field_validator("model_catalogue_seed")
    @classmethod
    def _check_catalogue_seed(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_ENTRIES or len(set(value)) != len(value):
            raise ValueError(f"at most {MAX_ENTRIES} distinct model ids")
        if not all(is_model_id(model) for model in value):
            raise ValueError("each model id is trimmed, non-empty, at most 200 chars")
        return value

    # IMAGES-AUDITED: ``POST /v1/images/generations``. ``images_url`` empty (the default)
    # disables the route: every request gets an explicit 501 ``images_not_configured``
    # and an audit row, never a bare 404. ``images_api_key`` is the default upstream's
    # bearer (empty = no header); it comes from a secret and is never logged.
    # ``images_routes`` maps a model PREFIX to ``{"base_url", "api_key_env"}`` and is
    # matched by the shared ``resolve_chat_upstream`` (first match wins).
    images_url: str = ""
    images_api_key: str = Field(default="", repr=False)
    images_routes: dict[str, ImagesRoute] = {}
    images_max_n: int = 1
    images_allowed_sizes: list[str] = ["1024x1024"]
    images_max_prompt_chars: int = 2000
    # Strictly below the BFF's ``orchestrator_timeout_seconds`` (120) so the server's
    # 504 and its audit row win the race (tests/test_images_route.py::TestACA3TheImageTimeoutIsBelowTheBffs).
    images_upstream_timeout_s: float = 90.0
    images_max_response_bytes: int = 16_000_000
    # B6 WEB-SEARCH-AUDITED: ``POST /v1/web/search``. ``web_search_provider`` empty (the
    # default) disables the route: every request gets an explicit 501 and an audit row.
    # ``searxng`` | ``api`` selects ONE provider; any other value fails at load. What a page
    # fetch may read is NOT a setting: it is the read-policy file in object storage.
    web_search_provider: str = ""
    web_search_searxng_url: str = ""
    web_search_api_url: str = ""
    web_search_api_key: str = Field(default="", repr=False)
    # Plain http for page fetches exists for tests only: refused unless ``env == "test"``.
    web_search_allow_http: bool = False
    web_search_page_max_bytes: int = 1_000_000
    web_search_page_timeout_s: float = 5.0
    web_search_provider_timeout_s: float = 8.0
    web_search_total_timeout_s: float = 25.0
    web_search_page_excerpt_chars: int = 4000
    web_search_excerpt_total_chars: int = 12000
    # The fetcher workload (own Deployment and service account). Empty = fetch in process.
    web_search_fetcher_url: str = ""
    web_search_rate_per_hour: int = 30
    # ADDENDUM-4: the engine CEILING (chart value webSearch.searxng.engines), a JSON list
    # of SearXNG engine names. Empty = this deployment selects no engines.
    web_search_engines: tuple[str, ...] = ()
    # LC-5 / M3-WU-4 (llama endpoint isolation locks) — the ONE shared bearer
    # key the three host llama-servers (chat :11435, embed :11436, summariser
    # :11437) are launched with (``--api-key-file``). It is delivered to the
    # pod as three settings so a later split of the key costs nothing; the
    # chart's Vault agent template exports the same value under all three
    # names (``memoryServer.llmApiKey.enabled``). Empty (the default) sends
    # no ``Authorization`` header, so an unlocked environment keeps working
    # (an unlocked llama-server ignores the header). Never a literal in git.
    llama_api_key: str = ""
    embed_url: str = "http://host.docker.internal:11436/v1"
    # ADR-047 — embedding always runs on the dedicated nomic-embed-server;
    # the request gateway hosts no in-process model. 768-dim.
    embed_model: str = "nomic-embed-text"
    # LC-5 — bearer key for the dedicated embed server (see ``llama_api_key``).
    embed_api_key: str = ""

    # ChromaDB configuration (server mode — ADR-020)
    chroma_url: str = "http://localhost:8000"
    chroma_collection: str = "audittrace"
    chroma_token: str | None = None

    # PostgreSQL configuration (Phase 1+)
    postgres_url: str | None = None
    postgres_db: str = "audittrace"
    postgres_user: str = "audittrace"
    postgres_password: str | None = None
    postgres_host: str = "localhost"
    postgres_port: int = 5432

    # Langfuse observability
    langfuse_host: str = "http://localhost:3000"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_enabled: bool = False

    # OAuth2 / Keycloak configuration (ADR-022, ADR-023, DESIGN §15)
    auth_enabled: bool = False
    keycloak_url: str = "http://localhost:8080"
    keycloak_realm: str = "audittrace"
    keycloak_issuer: str = ""
    keycloak_jwks_url: str = ""
    # ADR-032: additional ``iss`` values to accept on inbound JWTs.
    # Primary ``keycloak_issuer`` is the docker-network-internal URL
    # that service-account flows (client_credentials, client-JWT) mint
    # tokens against. Human-facing Device Flow tokens arrive via the
    # Traefik-exposed hostname and carry a different ``iss`` even
    # though they're signed by the same Keycloak. Putting the
    # externally-resolvable URL here lets both token families pass
    # validation. Empty list keeps the existing single-issuer
    # behaviour — no behaviour change for deployments that do not
    # enable Device Flow.
    keycloak_issuer_extras: list[str] = []
    jwt_audience: str = "audittrace-server"

    # Multi-user identity gate (ADR-026 §15).
    # When False (default during the migration), require_user returns a
    # sentinel UserContext with admin scopes for backwards compatibility.
    # Phase 5 will flip this to True after cross-user isolation tests land.
    auth_required: bool = False
    # BFF-CHAT-ROUTE-ERRORS ADDENDUM-3: ``POST /interactions/refusals`` is
    # mounted only when this names the SPIFFE identity of its one writer (the
    # LibreChat BFF's service account), and admits only that mesh peer. Empty
    # (the default, and every deployment without a STRICT mesh): no route.
    refusal_ingest_writer: str = ""
    # IR-1 ADDENDUM-5: the SPIFFE identity of the one workload that may read the request
    # limits in force (the BFF). Empty: no such route. An identity, never a limit.
    request_limits_reader: str = ""
    # The client a subject token must have been issued to (its ``azp``).
    refusal_ingest_subject_client: str = "audittrace-librechat"

    # CONSOLE-AUDIT-EVIDENCE: the database roles that read ``interactions`` across users
    # by design, served in ``visibility.answer.service_readers``. A comma-separated list
    # of role names rendered by the chart from the summariser role, or the literal
    # ``operator-managed`` (the chart renders it when the summariser SQL is not
    # rendered). Fail closed: unset or blank is ``operator-managed``, i.e. "unverified".
    evidence_service_readers: str = "operator-managed"

    # Redis-backed token cache (DESIGN §15.4 / §15.4a). The cache holds
    # validated JWT claims keyed on sha256(token) so the hot path skips
    # JWKS validation entirely.
    redis_url: str = "redis://localhost:6379/0"
    redis_password: str | None = None
    # F39: the Redis ACL user this service authenticates as (None = the
    # ``default`` user, today's behaviour). The chart sets it once Redis ACL
    # users exist (charts/audittrace values-redis-acl.yaml); the password then
    # comes from Vault for that user.
    redis_username: str | None = None
    token_cache_ttl_seconds: int = 300

    # In-memory JWKS cache TTL. JWKS keys rotate slowly; refetching on
    # every request would beat up Keycloak. 5 minutes is the same TTL
    # most OIDC clients pick by default, and falls inside Keycloak's
    # default key rotation interval (~12 h) by 144x — fast enough for
    # rotation pickup, slow enough to absorb startup races.
    jwks_cache_ttl_seconds: int = 300
    # A token naming a kid the cache does not hold triggers at most ONE JWKS
    # fetch per this many seconds (BFF-CHAT-ROUTE-ERRORS ADDENDUM-3).
    jwks_refresh_min_interval_seconds: int = 30

    # Memory tiering configuration
    memory_cache_ttl: int = 3600  # seconds
    memory_max_context_turns: int = 117000  # ~131k - system prompt - output buffer
    # nomic-embed-text v1.5 dimension (server-side embedding, ADR-047).
    # In-process fallback (all-MiniLM-L6-v2) is 384-dim. Informational —
    # ChromaDB owns the on-disk vector width per collection.
    memory_embedding_dim: int = 768

    # 4-layer memory: layers 1+2 are S3-only (MinIO) — no filesystem paths.
    # See feedback_storage_always_s3 for the durable rule (2026-05-03 sweep).
    llama_proxy_timeout: int = 120  # seconds — DEPRECATED: use llama_chunk_timeout
    llama_chunk_timeout: int = 600  # seconds — per-chunk idle timeout (ADR-034).
    # 600s accommodates first-chunk delay on 27B Q4 + consumer GPU,
    # where prompt eval for ~5K-token prompts (e.g. OpenCode's tool-laden
    # system prompt) routinely exceeds 120s before the first token streams.
    # Once tokens flow, idle resets per chunk, so this only bounds initial
    # prompt eval + any genuine upstream hang.
    sse_keepalive_interval: int = 15  # seconds — SSE keep-alive interval (ADR-034)

    # Object storage (ADR-027 + ADR-006) — replaces filesystem bind mounts.
    #
    # ``object_storage_backend`` selects the backend at startup; the factory
    # in ``audittrace.dependencies`` dispatches to either
    # :class:`MinIOObjectStorageProvider` (default, laptop/homelab/k3s) or
    # :class:`AWSObjectStorageProvider` (EKS, IRSA-native).
    #
    # MinIO path: requires ``minio_secret_key`` (else fail fast at startup).
    # AWS path: requires ``aws_region`` + ``aws_bucket``;
    # ``aws_use_irsa=True`` (default) means boto3 reads
    # ``AWS_ROLE_ARN`` + ``AWS_WEB_IDENTITY_TOKEN_FILE`` from the
    # EKS pod-identity webhook — no key plumbing needed.
    #
    # No filesystem fallback (``feedback_storage_always_s3``, 2026-05-03).
    object_storage_backend: str = "minio"  # "minio" | "aws"
    # MinIO fields (legacy names preserved for backwards compatibility)
    minio_url: str = "http://localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = ""
    minio_shared_bucket: str = "memory-shared"
    minio_private_bucket: str = "memory-private"
    # AWS S3 fields (used only when object_storage_backend = "aws")
    aws_region: str = ""
    aws_bucket: str = ""  # When set, overrides minio_shared_bucket for AWS path
    # ADR-062 Phase B (WU-B1) — private-tier parity with ``aws_bucket``. Value
    # + the S3/EKS provisioning of ``memory-private`` are the deferred cloud
    # follow-up ([[#417]]); the field exists now so the code is env-
    # parameterized (portability invariant) even though it is unset on the
    # laptop/MinIO path this PR targets.
    aws_private_bucket: str = ""
    aws_endpoint_url: str = ""  # Optional — for S3-compatible non-AWS endpoints
    aws_use_irsa: bool = True
    aws_access_key_id: str = ""  # Only when aws_use_irsa=False
    aws_secret_access_key: str = ""  # Only when aws_use_irsa=False

    # ─────────────── ADR-025 — memory-as-tools ──────────────────────────────
    # Kill switch (§Decision.4). During the rollout the default is the legacy
    # inject path so production behaviour is unchanged until an operator flips
    # the env var. After the Phase 7 canary week the default will flip to
    # "tools".
    memory_mode: str = "inject"  # "inject" | "tools"

    # Hard iteration cap for the proxy-internal tool-call loop (§Decision.2).
    # A misbehaving model could otherwise loop forever on tool_calls; the cap
    # short-circuits with a WARNING log and returns whatever text accumulated.
    # Operator-tunable in case a cap-hit is observed in production.
    memory_tool_loop_max_iterations: int = 5

    # Redis-backed tool result cache TTL (§Decision.8). Non-zero enables the
    # ToolResultCache; 0 disables both get and put so the handler always runs
    # and nothing is stored. Cache keys are namespaced under
    # "sovereign:tool-result:" — disjoint from the TokenCache namespace.
    memory_tool_cache_ttl_seconds: int = 900

    # MEMORY-SERVER-SILENT-TRUNCATION: the one size bound of every memory
    # write path (upload of non-PDF text, per-layer create/update, semantic
    # upsert, MCP write tools), on the UTF-8 length of the document, in bytes.
    # Over the bound: 413, nothing stored, nothing indexed. A PDF at upload has
    # ``pdf_upload_max_size_mb``. Not measured: the fold time of a document of
    # this size on the real embedder. The request-body ceilings derived from it
    # (``services.memory_write_limit.request_body_ceiling``) are a multiple of
    # it, so a larger value raises the memory the server may hold per request.
    memory_max_document_bytes: int = Field(default=4_194_304, gt=0)

    # ─────────────── M3 slice 1 — sources trailer (spec §3 / §4.4) ──────────
    # Kill switch, default OFF so /v1/chat/completions is byte-identical for
    # every existing consumer until an operator opts in for the LibreChat
    # pilot console. "trailer" appends a deterministic markdown "Sources
    # consultées" block built from the RECORDED recall matches in the
    # tool-call row (ADR-060 source_ref) — never model-generated. See
    # routes/_sources_trailer.py.
    response_sources: str = "off"  # "trailer" | "off"

    # Optional override file for the memory tool registry (§Decision.3).
    # Decorators at import time populate the base registry; this TOML file —
    # if present — overlays per-tool config (disable, retune scope, rename,
    # override description). Cannot add new handlers. Absent file at runtime
    # is not an error; the decorator-built registry is authoritative.
    tools_config_path: str = "tools.toml"

    # ─────────────── ADR-030 — session summariser ────────────────────────────
    # Dedicated llama-server endpoint for background session summarisation.
    # Separate port so summarisation never contends with the interactive
    # tool-loop on the Qwen slot. Falls back to llama_url when the dedicated
    # Mistral endpoint is not running so the feature degrades rather than
    # crashes.
    summarizer_url: str = "http://host.docker.internal:11437/v1"
    summarizer_model: str = "mistral-7b-summarizer"
    # LC-5 — bearer key for the dedicated summariser server (see
    # ``llama_api_key``); empty sends no header.
    summarizer_api_key: str = ""

    # Optional dedicated database URL for the summariser worker. The
    # main memory-server connects as the non-superuser ``audittrace_app``
    # role so RLS policies apply to every proxy query (ADR-026 §16
    # Phase 4). The summariser is an admin-grade batch worker that
    # must read across every user's interactions to build audit-time
    # summaries; that requires the owner role so
    # ``SET LOCAL row_security = off`` (in the read transaction)
    # actually bypasses RLS. When unset, falls back to the main
    # ``database_url`` (useful for tests where RLS is a no-op).
    summarizer_postgres_url: str | None = None

    # Kill switch. When False the background task is never started, even if
    # the server is otherwise configured correctly.
    summarizer_enabled: bool = True

    # Idle window — a session becomes eligible for summarisation once its
    # most recent interaction is older than this threshold. Short enough
    # that today's sessions get summarised before tomorrow's work starts,
    # long enough that we do not summarise mid-conversation.
    summarizer_idle_minutes: int = 15

    # Wake cadence for the background loop.
    summarizer_interval_minutes: int = 5

    # Upper bound on sessions processed per wake cycle. Protects against a
    # first-run spike when there are thousands of unsummarised sessions.
    summarizer_max_per_cycle: int = 10

    # Backlog #10 — pre-flight ctx-window guard.
    # llama-server's ``--ctx-size`` for the summariser model. When the rendered
    # transcript would exceed this minus headroom, the summariser truncates
    # oldest turns until it fits, rather than letting llama-server reject the
    # request with HTTP 400 and re-trying every 5 min indefinitely (the
    # 2026-04-22 incident, see project_summarizer_400.md).
    #
    # FALLBACK ONLY since 2026-06-09: the worker now auto-detects the real
    # ``n_ctx`` from the server's ``/props`` at startup and prefers it over
    # this value (see SessionSummarizer._resolve_ctx_tokens). This default is
    # used only when ``/props`` is unreachable. The 2026-06-09 incident was a
    # drift of exactly this kind — config said 32768, the live server ran
    # 8192, the guard waved oversized prompts through, every cycle 4xx/5xx'd.
    summarizer_ctx_tokens: int = 32768
    # Output-token reservation: max_tokens=600 in the request; pad with a
    # small safety margin against tokenizer drift.
    summarizer_ctx_reserve_tokens: int = 700

    # ─────────────── PDF ingestion bomb defenses (gap-inventory #18) ──────
    # Defense in depth — pymupdf does not bound resource usage by default,
    # and a 2 KiB malformed PDF can specify enormous page counts, deeply
    # nested resources, or content streams that decompress to gigabytes.
    # See docs/architecture/pdf-ingestion-gaps.md §2.5 for the threat
    # model. Multi-layer because pymupdf does not expose stream
    # decompression-ratio at the API level — we can't predict a single
    # ratio, so we cap shape (size, pages, xrefs) AND content (per-page
    # extracted text) AND time (parse timeout). Each layer catches a
    # different bomb shape; together they bound the worst case.
    pdf_max_size_mb: int = 200
    # The bound on a PDF at UPLOAD (the request holds the whole file in memory
    # once; later copies, e.g. the hash and the quarantine put, are not counted
    # here). Never above ``pdf_max_size_mb``, which stays the fold's bound for
    # objects that reached storage another way. With the memory server's
    # container limit this bounds the uploads in flight at AT MOST
    # limit / this value, before the process's own steady usage is subtracted.
    pdf_upload_max_size_mb: int = Field(default=64, gt=0)
    pdf_max_pages: int = 2000
    # Total declared object count in the PDF cross-reference table.
    # Benign documents are typically O(10²-10⁴); bombs use O(10⁶+).
    pdf_max_xref_count: int = 100_000
    # Total wall-clock budget for one PDF's parse + extract loop. The
    # check fires at page-boundary granularity (signal.alarm doesn't
    # work in FastAPI's worker-thread pool), so individual pymupdf
    # calls can still spike past this — but the total stays bounded
    # to ~timeout + one-page latency.
    pdf_parse_timeout_seconds: int = 300
    # Per-page extracted text byte cap. The decompression-ratio defense:
    # if a single page yields >10 MB of text, that's bomb-shaped (a
    # benign 50-page paper has ~50-500 KB total text). The check fires
    # AFTER ``page.get_text()`` returns, so a single page can still
    # transiently allocate up to this size — but the file as a whole
    # cannot decompress to gigabytes through repeated small streams.
    pdf_max_page_text_bytes: int = 10_000_000

    # ─────────────── PDF redaction policy (gap-inventory #8) ──────────────
    # Unflattened redaction annotations carry the redacted text in the
    # underlying content stream; indexing them would expose data the
    # author intended to remove. This is a confidentiality bug, not a
    # feature gap. See docs/architecture/pdf-ingestion-gaps.md §2.2.
    #
    # "reject" (default) — refuse the whole document on first
    # redaction-bearing page. Strict + safe; the right default.
    #
    # "clip-extract" — for advanced operators who explicitly accept
    # the residual risk (the underlying stream may still leak through
    # other paths): extract block-level text and drop blocks whose
    # bbox intersects any redaction rect. Pages without redactions
    # index normally; pages with redactions emit ``redaction_status =
    # "clipped"`` so auditors can see what was filtered.
    pdf_redaction_policy: str = "reject"

    # ─────────────── PDF signature validation (gap-inventory #12) ─────────
    # Detect-and-record only in v1 — every chunk metadata carries a
    # ``signature_status`` field; auditors can query for invalid /
    # tampered / unsigned content. Future revisions can flip a flag
    # to reject on invalid (defense-in-depth for high-assurance
    # corpora). See docs/architecture/pdf-ingestion-gaps.md §2.3.
    pdf_signature_check_enabled: bool = True
    # Filesystem path to a PEM bundle of additional trust-anchor
    # certificates (e.g. operator's internal CA). Empty string =
    # consult the configured TrustStoreProvider (default S3 +
    # MinIO) at first signature check; falls through to certifi
    # + OS trust store if the Provider has no bundle stored yet.
    # Pre-ADR-052 deployments that mount a PEM via Vault Agent at
    # ``/etc/audittrace/trust-store.pem`` continue to work — set
    # this to the mount path; takes precedence over the Provider.
    # ADR-052 §2.
    pdf_signature_trust_store: str = ""
    # ADR-052 §2 — Trust-store Provider/Builder selection.
    # ``pdf_trust_store_provider`` chooses the storage layer; ``s3``
    # is the default (MinIO at the bucket + key below). ``file``
    # uses ``pdf_signature_trust_store`` directly (pre-ADR-052
    # backwards-compat — the Provider is essentially read-only,
    # store() is a no-op). VaultTrustStoreProvider documented in
    # the ADR but not implemented in PR 3.
    pdf_trust_store_provider: str = "s3"
    # ``pdf_trust_store_builder`` chooses the sourcing layer.
    # ``eu_lotl`` walks the EU List of Trusted Lists via
    # pyhanko[etsi] (EU eIDAS qualified TSPs across all 27
    # member states). ``swiss_tsl`` walks the Swiss federal
    # Trusted List published by OFCOM/BAKOM (ADR-053 — adds
    # Swiss-jurisdiction qualified TSPs incl. SwissSign +
    # Swisscom Trust Services). ``composite`` runs both (and any
    # future jurisdictional builder) and concatenates the
    # bundles — the recommended default for any deployment
    # serving signed-document workflows in either jurisdiction.
    # ``static`` concatenates a directory of operator-supplied
    # PEMs (test/dev + air-gapped customers).
    pdf_trust_store_builder: str = "composite"
    # When ``pdf_trust_store_builder == "composite"`` this is the
    # comma-separated list of inner builders (in order). Each entry
    # must be one of {``eu_lotl``, ``swiss_tsl``, ``static``}.
    # Default ``eu_lotl,swiss_tsl,static`` covers the EU + CH
    # jurisdictions plus operator-vendored roots (Backlog #13
    # closed 2026-05-15: SwissSign 2020-2 root extracted from
    # `main_signed.pdf` PAdES chain and shipped via the chart).
    pdf_trust_store_composite_builders: str = "eu_lotl,swiss_tsl,static"
    # Filesystem path to the Swiss TSLO (Trust List Operator)
    # signing certificate, vendored in the chart at
    # ``charts/audittrace/trust-store/swiss-federal-tsl/CH-TL-cert.der``
    # and mounted into memory-server via ConfigMap. Read by the
    # SwissTslTrustStoreBuilder to validate the Swiss TSL's XAdES
    # signature before registering any TSP. SHA-1 fingerprint
    # ``e8638362 5130bdf0 1e42a317 6501e079 261b137f`` was OOB-
    # verified against
    # https://uri.tsl-switzerland.ch/TrstSvc/TrustedList/schemerules/CH/index.html
    # on 2026-05-09. ADR-053 §4.
    pdf_trust_store_swiss_tslo_cert_path: str = (
        "/etc/audittrace/swiss-federal-tsl/CH-TL-cert.der"
    )
    # S3-Provider object location: bucket re-uses the existing
    # ``minio_shared_bucket`` (memory-shared by default — ADR-027
    # §2 — public to all authenticated users since trust roots
    # are public CAs); key is single-object under
    # ``trust-store/`` to mirror the ``episodic/``, ``procedural/``
    # prefix convention.
    pdf_trust_store_s3_key: str = "trust-store/eu-lotl-bundle.pem"
    # Static-Builder source directory. Operator-supplied PEMs
    # under this path are concatenated by
    # ``StaticTrustStoreBuilder``. Default points at the chart-
    # mounted ConfigMap (`configmap-static-roots.yaml`), which
    # ships the SwissSign 2020-2 root by default (Backlog #13).
    # Empty string disables the static builder.
    pdf_trust_store_static_dir: str = "/etc/audittrace/static-roots"

    # ─────────────── PDF OCR (gap-inventory #1, ADR-050 tier-B) ───────────
    # Tesseract-backed OCR fallback for raster-only pages
    # (`page.get_text() == ""` AND `page.get_images()` non-empty).
    # The actual ``tesseract`` binary + language packs ship in the
    # Dockerfile (apt). Locally, missing binary triggers graceful
    # degradation: pages without a text layer get a
    # ``no_text_layer`` extraction-warning and zero chunks rather
    # than crashing. Operator can disable OCR entirely (e.g. to
    # keep the index path fast on a corpus known to be all-native-text)
    # by setting AUDITTRACE_PDF_OCR_ENABLED=false.
    pdf_ocr_enabled: bool = True
    # Languages Tesseract loads. Plus-separated; matches Tesseract's
    # CLI ``-l`` argument shape. Default = English + the three CH
    # national languages (de, fr, it). Each language pack adds
    # ~10 MB to the image; keep the default minimal.
    pdf_ocr_languages: str = "eng+deu+fra+ita"
    # DPI for page-to-PNG rasterisation before Tesseract reads. 300
    # is Tesseract's recommended sweet spot for accuracy (>200 quality
    # rises noticeably; >400 the curve flattens). Per-page memory at
    # 300 DPI A4 ≈ 3 MB, freed before the next page.
    pdf_ocr_dpi: int = 300

    # ─────────────── ADR-046 — async chat persistence ─────────────────────
    # Opt-in (`X-Persist-Mode: async` request header) Redis-Streams-backed
    # async write of the InteractionRecord. Each pod runs one consumer in
    # the `async_persist_group` consumer group; multi-pod safe by Redis
    # consumer-group routing semantics.
    #
    # Default OFF — toggled to ON in chart values once live evidence
    # captures the multi-pod behaviour (`feedback_test_and_evidence`).
    # While OFF: the producer never sees the async branch even if the
    # caller sends `X-Persist-Mode: async`; the consumer worker is not
    # started in lifespan. Zero runtime impact.
    async_persist_enabled: bool = False
    async_persist_stream: str = "audittrace:persist:stream"
    async_persist_dlq: str = "audittrace:persist:dlq"
    async_persist_group: str = "audittrace-persisters"
    # XREADGROUP BLOCK timeout (ms). Long enough that the consumer
    # parks gracefully when idle, short enough that shutdown drains in
    # under one BLOCK window after cancellation.
    async_persist_block_ms: int = 5000
    # Max entries pulled per XREADGROUP iteration.
    async_persist_batch_size: int = 10
    # Threshold (delivery_count from XPENDING) at which a stuck message
    # is moved to the DLQ stream and XACKed off the main stream. Must
    # be > 1 so transient errors get at least one retry.
    async_persist_max_deliveries: int = 5
    # XPENDING IDLE window (ms): on consumer iteration, any message
    # that has been pending longer than this without an XACK is
    # eligible for re-claim by THIS consumer (the prior owner is
    # presumed dead — pod restart, OOM, network partition).
    async_persist_pending_idle_ms: int = 60000

    # ─────────────── ADR-048 — ingestion content-control ─────────────────
    # PR-B3: PDF uploads land in a quarantine prefix and trigger an
    # AMQP scan-request. Markdown / non-PDF uploads keep the existing
    # synchronous direct-PUT path. Default OFF so the service starts
    # cleanly without RabbitMQ in dev / unit tests; the chart sets
    # this true once the broker subchart (PR-B2.5) is up.
    scan_pipeline_enabled: bool = False
    # AMQP connection URL (aio_pika.connect_robust). Same broker as
    # the topology bootstrap Job created in PR-B2.5.
    scan_amqp_url: str = ""
    # Topic exchange + routing-key prefix. Mirrors content-control's
    # Settings — must match on both sides or the bound queue won't
    # route. Closed-set in cross-repo `contracts/v1.yaml`.
    scan_request_exchange: str = "audittrace.scan"
    scan_request_routing_key: str = "scan.requested"
    # Quarantine MinIO key prefix. Memory-server PUTs here; content-
    # control reads here (and only here). Bucket-policy enforcement
    # of the read-side denylist lands in PR-B7.
    scan_quarantine_prefix: str = "quarantine"
    # Producer drain interval — how long the publisher's background
    # task waits for new ScanRequest entries before re-checking the
    # outbox. Short enough that 202 → broker delivery is sub-second
    # under load; long enough that an idle service doesn't burn CPU.
    scan_publisher_drain_interval_ms: int = 100
    # Janitor query interval — how often the background task scans
    # `memory_items WHERE published_at_ms IS NULL AND created_at_ms
    # < NOW()-grace`. The grace window must be > the publisher's
    # typical drain latency so a healthy publish-in-flight isn't
    # double-published. 60s grace + 30s interval handles that.
    scan_janitor_interval_seconds: int = 30
    scan_janitor_grace_seconds: int = 60

    # ─── IR-1 image intake ────────────────────────────────────────────────
    # Infrastructure bounds only: changing one needs a new pod. The switches
    # (enabled, accepted formats, keep original, the two caps) live in the
    # runtime policy file and have no setting.
    image_ingest_max_bytes: int = Field(default=25_000_000, gt=0)
    image_ingest_max_pixels: int = Field(default=50_000_000, gt=0)
    image_ingest_max_files: int = Field(default=20, gt=0)
    image_ingest_intake_concurrency: int = Field(default=4, ge=1)
    image_ingest_request_concurrency: int = Field(default=4, ge=1)
    image_ingest_max_request_bytes: int = Field(default=51_048_576, gt=0)
    # One deadline for receiving the whole body of an image request; it frees
    # the request's place. It never bounds the handler.
    image_ingest_body_timeout_seconds: int = Field(default=300, ge=0)
    image_ingest_staging_grace_seconds: int = Field(default=3600, ge=0)
    scan_image_routing_key: str = "scan.image.requested"
    scan_image_queue: str = "audittrace.scan.image.requests"

    # ─── SPEC #387 Phase 1 — auto-index outbox (WU-2/WU-3) ────────────────
    # One hop after the scan outbox above: ``IndexWorker`` drains the
    # in-process index queue that ``ScanVerdictConsumer`` feeds on every
    # ``scanned_clean`` verdict; ``IndexJanitor`` re-drives any
    # ``indexed_at_ms IS NULL`` row past the grace window. Same two-knob
    # shape as ``scan_janitor_*`` above — grace must be > the worker's
    # typical embed+upsert latency so a healthy index-in-flight isn't
    # double-indexed (idempotent upsert makes double-indexing harmless,
    # but redundant work is still redundant work).
    index_janitor_interval_seconds: int = 30
    index_janitor_grace_seconds: int = 60
    # SPEC #450 — attempt cap before a non-permanent-code failure is
    # dead-lettered as ``max_attempts_exceeded``. Mirrors
    # ``async_persist_max_deliveries`` and the scan-side
    # ``x-delivery-limit=5`` (same "stop looping forever" shape, one
    # hop later in the pipeline).
    index_max_attempts: int = 5

    # ─── WU-6 (Sovereign-Attach EPIC, Part A) — session-memory GC janitor ─
    # ``SessionGCJanitor`` (services/session_gc_janitor.py) periodically
    # hard-DELETEs ``session_memory_items`` rows older than the retention
    # window — the ephemeral ``session`` layer (WU-1) has no corpus tier
    # and no soft-delete concept (A-b decision), so GC is a bounded hard
    # delete, not a tombstone. Flag-gated (default on) so an operator can
    # disable the sweep without removing the knobs — same shape as
    # ``summarizer_enabled``/``async_persist_enabled`` above.
    session_gc_enabled: bool = True
    # How often the janitor wakes up to sweep — same two-knob shape as
    # ``scan_janitor_*``/``index_janitor_*`` above.
    session_gc_interval_seconds: int = 300
    # A-a decision: a chat session's ephemeral scratch survives the
    # conversation plus the same-turn recall/promote window (WU-4/WU-5),
    # then is collected. Operator-tunable.
    session_retention_hours: int = 24

    # ─── ADR-063 Phase 2 Track B — MCP tool-broker gateway ─────────────────
    # Operator-configured downstream MCP servers AuditTrace brokers (proxies
    # + records) tool calls to. NO auto-discovery of untrusted servers — an
    # entry must be added here (portability invariant: env-parameterized,
    # laptop-default empty) before its tools are ever listed or callable.
    # Shape: {"<server-name>": {"url": "<downstream /mcp endpoint>",
    # "required_scope": "<scope gating every tool on this server>",
    # "timeout_seconds": "<optional, default 10>", "enabled": "<optional,
    # default true>"}}. Parsed by ``services.mcp_broker.get_downstream_registry``;
    # a malformed entry (missing url/required_scope) is skipped with a
    # logged warning rather than failing startup — one bad operator entry
    # must not take down the whole MCP surface. Populated from env
    # AUDITTRACE_MCP_BROKER_SERVERS (JSON object), same mechanism as
    # ``model_routes`` / ``keycloak_issuer_extras`` above. Empty dict (the
    # default) means Track B brokers nothing — Phase 1's read-tool manifest
    # is byte-identical until an operator configures a downstream server.
    mcp_broker_servers: dict[str, dict[str, str]] = {}
    # Default per-call timeout (seconds) when a server entry omits
    # "timeout_seconds". Applied to BOTH the discovery (tools/list) and the
    # dispatch (tools/call) request to that downstream server.
    mcp_broker_default_timeout_seconds: float = 10.0

    # Security
    cors_origins: list[str] = ["http://localhost:8765", "http://localhost:3000"]
    rate_limit_requests: int = 100
    rate_limit_window: int = 60  # seconds

    # OpenTelemetry (ADR-014.4)
    # When otlp_endpoint is empty, OTel runs in no-op mode (spans/metrics are
    # created but not exported). Set to a collector URL to activate export.
    otlp_endpoint: str = ""
    otel_service_name: str = "audittrace-server"
    metrics_enabled: bool = True
    tracing_enabled: bool = True
    # SQLALCHEMY-SPANS (Q2, default true): a declined / errored / refused OTel
    # instrumentor aborts startup instead of silently leaving a dead witness.
    # Never fires when ``tracing_enabled`` is false (result ``disabled``).
    instrumentation_strict: bool = True

    # #459 WU-459-1: decision-model client (llama.cpp ``/completion``).
    # Everything is default-off: ``decision_url == ""`` means no network call
    # is ever made and ``memory_routing_mode`` stays ``off``. Invalid values
    # stop startup on purpose (the operator sets these deliberately, so a
    # fail-closed config is the correct posture).
    decision_url: str = ""
    # Secret. Plain ``str`` is the existing pattern for secrets in this file
    # (``langfuse_secret_key`` / ``minio_secret_key`` / ``aws_secret_access_key``);
    # as with those, ``repr(Settings)`` contains it, so Settings must never be
    # logged. The decision client never logs Settings, headers or this value.
    decision_api_key: str = ""
    decision_model: str = ""
    # The launch label the server must report on ``GET /props``. Required when
    # ``decision_url`` is set so the identity comparison always runs.
    decision_model_alias: str = ""
    # sha256 (lowercase hex) of the GGUF file this deployment is pinned to.
    decision_model_digest: str = ""
    # TOTAL budget (ms) for one ``decide()`` across every HTTP call it makes.
    decision_timeout_ms: int = 2000
    # Client-side softmax temperature over the raw logprobs (never sent to
    # the runtime, which is always called at temperature 0).
    decision_temperature: float = 1.0
    # Free text recorded on every decision row (e.g. ``vulkan`` / ``f16``).
    decision_backend: str = ""
    decision_quantisation: str = ""
    # ``off`` | ``shadow``. ``acting`` is rejected in this slice.
    memory_routing_mode: str = "off"

    @field_validator("decision_timeout_ms")
    @classmethod
    def _decision_timeout_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("decision_timeout_ms must be > 0")
        return v

    @field_validator("decision_temperature")
    @classmethod
    def _decision_temperature_positive_finite(cls, v: float) -> float:
        if not math.isfinite(v) or v <= 0:
            raise ValueError("decision_temperature must be > 0 and finite")
        return v

    @field_validator("web_search_provider")
    @classmethod
    def _web_search_provider_known(cls, v: str) -> str:
        from audittrace.services.web_search.selection import PROVIDERS

        if v not in PROVIDERS:
            raise ValueError(
                f"web_search_provider must be one of {list(PROVIDERS)}, got {v!r}"
            )
        return v

    @field_validator("web_search_engines")
    @classmethod
    def _web_search_engines_named(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        from audittrace.services.web_search.engine_names import engine_list

        return engine_list(v) if v else ()

    @field_validator("web_search_total_timeout_s")
    @classmethod
    def _web_search_total_timeout_in_range(cls, v: float) -> float:
        if not 0 < v <= 120:
            raise ValueError(
                "web_search_total_timeout_s must be greater than 0 and at most 120"
            )
        return v

    @field_validator(
        "web_search_page_timeout_s",
        "web_search_provider_timeout_s",
        "web_search_page_max_bytes",
        "web_search_page_excerpt_chars",
        "web_search_excerpt_total_chars",
    )
    @classmethod
    def _web_search_bound_positive(cls, v: float, info: Any) -> float:
        if not math.isfinite(v) or v <= 0:
            raise ValueError(f"{info.field_name} must be > 0 and finite")
        return v

    @field_validator("web_search_rate_per_hour")
    @classmethod
    def _web_search_rate_in_range(cls, v: int) -> int:
        if not 1 <= v <= 1000:
            raise ValueError("web_search_rate_per_hour must be between 1 and 1000")
        return v

    @field_validator("memory_routing_mode")
    @classmethod
    def _memory_routing_mode_known(cls, v: str) -> str:
        if v not in _MEMORY_ROUTING_MODES:
            raise ValueError(
                "memory_routing_mode must be 'off' or 'shadow' "
                f"('acting' is not available in this release), got {v!r}"
            )
        return v

    @model_validator(mode="after")
    def _web_search_cross_field(self) -> Self:
        if self.web_search_allow_http and self.env != "test":
            raise ValueError(
                "web_search_allow_http is for tests only: it is refused unless env is 'test'"
            )
        if self.web_search_engines and self.web_search_provider != "searxng":
            raise ValueError(
                "web_search_engines is supported only with web_search_provider 'searxng'"
            )
        return self

    @model_validator(mode="after")
    def _decision_cross_field(self) -> Self:
        if self.decision_url:
            # Imported here: the decision package imports this module.
            from audittrace.services.decision.token_tables import table_for

            if table_for(self.decision_model_digest) is None:
                raise ValueError(
                    "decision_model_digest has no vendored added-token table "
                    "(must be the lowercase sha256 of a pinned model): an "
                    "unknown model has no control-token denylist and may not "
                    "take decisions"
                )
            if not self.decision_model_alias:
                raise ValueError(
                    "decision_model_alias is required when decision_url is set"
                )
        if self.memory_routing_mode == "shadow" and not self.decision_url:
            raise ValueError(
                "memory_routing_mode='shadow' requires decision_url to be set"
            )
        return self

    @property
    def database_url(self) -> str | None:
        """Async PostgreSQL URL (asyncpg) — the runtime engine driver.

        memory-server runs its data layer on asyncio (AsyncSession) so the
        event loop is never blocked on DB I/O under load. Alembic + the
        sync RLS oracle test use ``database_url_sync`` instead.
        """
        if self.postgres_url:
            return _as_async_url(self.postgres_url)
        if self.postgres_password:
            return (
                f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
                f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
            )
        return None

    @property
    def database_url_sync(self) -> str | None:
        """Sync PostgreSQL URL (psycopg2) — Alembic migrations + the RLS
        isolation oracle test, which run out-of-band of the request loop."""
        url = self.database_url
        return _as_sync_url(url) if url else None

    @property
    def summarizer_database_url(self) -> str | None:
        """URL for the summariser's Postgres connection.

        Prefers the explicit ``summarizer_postgres_url`` (owner-role
        credentials) so the RLS-bypass ``SET LOCAL row_security = off``
        in the read transaction actually takes effect. Falls back to
        the main ``database_url`` when unset — acceptable for tests
        (SQLite has no RLS) and single-tenant dev deployments.
        """
        if self.summarizer_postgres_url:
            # The summariser runs on AsyncSession (async_sessionmaker), so its
            # engine needs the asyncpg driver too. The operator-supplied
            # owner-role URL is typically psycopg2/driverless — normalise it,
            # else URLPostgresFactory's create_async_engine raises
            # "psycopg2 is not async" and crashes startup. ADR-030.
            return _as_async_url(self.summarizer_postgres_url)
        return self.database_url

    @property
    def langfuse_enabled_flag(self) -> bool:
        """Check if Langfuse is properly configured."""
        return (
            self.langfuse_enabled
            and bool(self.langfuse_host)
            and bool(self.langfuse_public_key)
        )

    @property
    def auth_configured(self) -> bool:
        """Check if OAuth2 is properly configured."""
        return (
            self.auth_enabled
            and bool(self.keycloak_issuer)
            and bool(self.keycloak_jwks_url)
        )


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance (12-factor pattern)."""
    settings = Settings()
    logger.debug(
        "Loaded settings: host=%s port=%s log_level=%s auth_enabled=%s "
        "otlp_endpoint=%s metrics_enabled=%s",
        settings.host,
        settings.port,
        settings.log_level,
        settings.auth_enabled,
        settings.otlp_endpoint or "<disabled>",
        settings.metrics_enabled,
    )
    return settings
