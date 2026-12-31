"""Dependency injection for audittrace-server.

ADR-020: PostgreSQL replaces SQLite. ChromaDB is server-mode only.
No file-based databases from this point forward.
"""

import asyncio
import inspect
import logging
from typing import Any, cast

from fastapi import Depends

from audittrace.auth import require_user
from audittrace.config import Settings, get_settings
from audittrace.db.factory import (
    ChromaDBFactory,
    HTTPChromaDBFactory,
    MockChromaDBFactory,
)
from audittrace.db.postgres import (
    InMemoryPostgresFactory,
    PostgresFactory,
    URLPostgresFactory,
)
from audittrace.identity import UserContext
from audittrace.logging_config import log_call
from audittrace.services.console_acl import (
    ConsoleAclEntriesService,
    MockConsoleAclEntriesService,
    PostgresConsoleAclEntriesService,
)
from audittrace.services.console_agents import (
    ConsoleAgentsService,
    MockConsoleAgentsService,
    PostgresConsoleAgentsService,
)
from audittrace.services.console_chat_projects import (
    ConsoleChatProjectsService,
    MockConsoleChatProjectsService,
    PostgresConsoleChatProjectsService,
)
from audittrace.services.console_conversation_tags import (
    ConsoleConversationTagsService,
    MockConsoleConversationTagsService,
    PostgresConsoleConversationTagsService,
)
from audittrace.services.console_conversations import (
    ConsoleConversationsService,
    MockConsoleConversationsService,
    PostgresConsoleConversationsService,
)
from audittrace.services.console_files import (
    ConsoleFilesService,
    MockConsoleFilesService,
    PostgresConsoleFilesService,
)
from audittrace.services.console_presets import (
    ConsolePresetsService,
    MockConsolePresetsService,
    PostgresConsolePresetsService,
)
from audittrace.services.console_prompts import (
    ConsolePromptsService,
    MockConsolePromptsService,
    PostgresConsolePromptsService,
)
from audittrace.services.console_tool_favorites import (
    ConsoleToolFavoritesService,
    MockConsoleToolFavoritesService,
    PostgresConsoleToolFavoritesService,
)
from audittrace.services.context_builder import (
    ContextBuilderService,
    DefaultContextBuilder,
)
from audittrace.services.conversational import (
    ConversationalService,
    MockConversationalService,
    PostgresConversationalService,
)
from audittrace.services.episodic import (
    EpisodicService,
    MockEpisodicService,
    S3EpisodicService,
    UserScopedEpisodicService,
)
from audittrace.services.memory_manifest import (
    MemoryManifestService,
    MockMemoryManifestService,
)
from audittrace.services.procedural import (
    MockProceduralService,
    ProceduralService,
    S3ProceduralService,
    UserScopedProceduralService,
)

# ADR-006 — direct ``minio.Minio`` import removed; the bare client is
# constructed inside the shared ``audittrace_object_storage`` package
# (MinIOObjectStorageProvider). dependencies.py only orchestrates the
# factory call.
from audittrace.services.semantic import (
    ChromaSemanticService,
    MockSemanticService,
    SemanticService,
    UserScopedSemanticService,
)
from audittrace.services.session_memory import (
    MockSessionMemoryService,
    PostgresSessionMemoryService,
    SessionMemoryService,
)
from audittrace.services.trust_store import (
    CompositeTrustStoreBuilder,
    EuLotlTrustStoreBuilder,
    MockTrustStoreProvider,
    S3TrustStoreProvider,
    StaticTrustStoreBuilder,
    SwissTslTrustStoreBuilder,
    TrustStoreBuilder,
    TrustStoreProvider,
)

logger = logging.getLogger(__name__)

# Collections the semantic recall default (``recall_semantic``, inject-mode
# ``/context``) searches when the caller names none. Single definition so the
# regression test asserts the same object production wires.
DEFAULT_RECALL_COLLECTIONS: tuple[str, ...] = (
    "decisions",
    "skills",
    "ai_research",  # legacy index-chromadb.py corpus (host-side script)
    "ai_research_papers",  # /memory/index?collections=ai_research_papers (PDF corpus, ADR-047 path)
    "scm_coursework",
    "semantic",  # #508: /memory/semantic CRUD + curator corpus publishes land here
)


def _resolve_coroutine(coro: Any) -> Any:
    """Run an awaitable to completion from synchronous code.

    The DI container's ``create_instance`` is synchronous but the ChromaDB
    factories are ``async def`` (#263). With no running loop (test-container
    build) use ``asyncio.run``; if a loop IS running (FastAPI lifespan)
    offload to a fresh loop on a worker thread so the active loop isn't
    blocked.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro)).result()


class DependencyContainer:
    """Container for dependency injection."""

    def __init__(self) -> None:
        self._factories: dict[str, ChromaDBFactory] = {}
        self._instances: dict[str, Any] = {}

    @log_call(logger=logger)
    def register_factory(self, name: str, factory: ChromaDBFactory) -> None:
        self._factories[name] = factory

    @log_call(logger=logger)
    def get_factory(self, name: str) -> ChromaDBFactory:
        if name not in self._factories:
            raise ValueError(f"Factory not registered: {name}")
        return self._factories[name]

    @log_call(logger=logger)
    def create_instance(self, name: str) -> Any:
        factory = self.get_factory(name)
        instance = factory.get_client()
        # #263: ChromaDB factories are ``async def get_client``. Resolve the
        # coroutine to a concrete client so the synchronous container API
        # keeps returning a usable instance (callers run before/outside the
        # request event loop).
        if inspect.iscoroutine(instance):
            instance = _resolve_coroutine(instance)
        self._instances[name] = instance
        return instance

    @log_call(logger=logger)
    def get_instance(self, name: str) -> Any:
        if name not in self._instances:
            self._instances[name] = self.create_instance(name)
        return self._instances[name]


# Global dependency container
container = DependencyContainer()


@log_call(logger=logger)
def register_default_dependencies(settings: Settings | None = None) -> None:
    """Register default dependencies based on configuration.

    Skips registration if the container already has services (test mode).
    """
    if container._instances:
        logger.debug("Container already populated — skipping registration (test mode)")
        return

    if settings is None:
        settings = get_settings()

    # ChromaDB — server mode with optional token auth (ADR-020)
    container.register_factory(
        "chromadb",
        HTTPChromaDBFactory(settings.chroma_url, token=settings.chroma_token),
    )

    # PostgreSQL factory — real DB required in local/production
    if settings.database_url:
        pg_factory: PostgresFactory = URLPostgresFactory(settings.database_url)
    elif settings.env == "test":
        logger.info("Test environment — using in-memory database")
        pg_factory = InMemoryPostgresFactory()
    else:
        raise RuntimeError(
            f"AUDITTRACE_ENV={settings.env} requires a database. "
            "Set AUDITTRACE_POSTGRES_PASSWORD or AUDITTRACE_POSTGRES_URL."
        )
    container._instances["postgres_factory"] = pg_factory

    _register_memory_services(settings, pg_factory)


def object_storage_config(settings: Settings) -> Any:
    """The ``ObjectStorageConfig`` of the settings. Raises :class:`RuntimeError` on
    misconfiguration (fail closed: no fallback backend)."""
    from urllib.parse import urlparse  # noqa: E402

    from audittrace_object_storage import ObjectStorageConfig  # noqa: E402

    backend = settings.object_storage_backend.lower()

    if backend == "minio":
        if not settings.minio_secret_key:
            raise RuntimeError(
                "MinIO backend selected but AUDITTRACE_MINIO_SECRET_KEY is empty. "
                "Either provide the key, or switch AUDITTRACE_OBJECT_STORAGE_BACKEND "
                "to 'aws'. Filesystem fallback removed in 2026-05-03 stabilization "
                "sweep — see feedback_storage_always_s3."
            )
        parsed = urlparse(settings.minio_url)
        config = ObjectStorageConfig(
            backend="minio",
            endpoint=(parsed.netloc or parsed.path),
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=(parsed.scheme == "https"),
        )
    elif backend == "aws":
        # ADR-062 Phase B (WU-B1) — ``aws_private_bucket`` is required
        # alongside ``aws_bucket`` for the same reason ``aws_bucket`` already
        # is: this function doesn't consume either value directly (the
        # bucket name is threaded per-service in ``_register_memory_services``
        # below), but failing fast here beats a private-tier write silently
        # misrouting to an empty bucket name at request time. Fail-closed
        # choice (ADR-062 Phase B population of the real S3 bucket + IAM
        # policy is deferred to [[#417]]; the guard exists now so a future
        # AWS-backend rollout cannot ship without it).
        if (
            not settings.aws_region
            or not settings.aws_bucket
            or not settings.aws_private_bucket
        ):
            raise RuntimeError(
                "AWS backend selected but AUDITTRACE_AWS_REGION, "
                "AUDITTRACE_AWS_BUCKET, or AUDITTRACE_AWS_PRIVATE_BUCKET is "
                "empty. Set all three. With aws_use_irsa=True (default) no "
                "other secrets are needed — boto3 resolves IRSA from the "
                "pod's ServiceAccount."
            )
        config = ObjectStorageConfig(
            backend="aws",
            region=settings.aws_region,
            endpoint_url=settings.aws_endpoint_url or None,
            use_irsa=settings.aws_use_irsa,
            access_key_id=settings.aws_access_key_id or None,
            secret_access_key=settings.aws_secret_access_key or None,
        )
    else:
        raise RuntimeError(
            f"unknown AUDITTRACE_OBJECT_STORAGE_BACKEND={backend!r}; "
            "expected 'minio' or 'aws'."
        )
    return config


def _create_object_storage_provider(settings: Settings) -> object:
    """Create the object-storage provider for episodic + procedural layers.

    Reads ``settings.object_storage_backend`` to dispatch to:

    - **MinIO** (default): ``settings.minio_*`` fields. ``minio_secret_key``
      MUST be non-empty (no filesystem fallback —
      ``feedback_storage_always_s3``, 2026-05-03).
    - **AWS S3**: ``settings.aws_region`` + ``aws_bucket`` required;
      ``aws_use_irsa=True`` (default) means boto3 picks up
      ``AWS_ROLE_ARN`` + ``AWS_WEB_IDENTITY_TOKEN_FILE`` from the EKS
      pod-identity webhook (no key plumbing).

    Wraps the resulting provider in
    :class:`QuarantineDenyingObjectStorageClient` (ADR-048 PR-B2) which
    refuses ``get_object`` calls whose key starts with ``quarantine/``.
    Application-layer half of the trust-boundary enforcement; the
    AWS-IAM / MinIO-IAM bucket-policy layer is the second half (PR-B7
    precedent).

    Raises :class:`RuntimeError` on misconfiguration. Startup-time
    failure is intentional — silent degradation would let a misrouted
    request hit anonymous storage.
    """
    from audittrace_object_storage import create_provider  # noqa: E402

    from audittrace.services.quarantine_denying_provider import (  # noqa: E402
        QuarantineDenyingObjectStorageClient,
    )

    config = object_storage_config(settings)
    backend = config.backend

    try:
        inner = create_provider(config)
        wrapped = QuarantineDenyingObjectStorageClient(inner)
        logger.info(
            "object-storage provider initialised — backend=%s, quarantine-deny=%s",
            backend,
            wrapped.quarantine_prefix,
        )
        return wrapped
    except Exception as exc:
        raise RuntimeError(
            f"object-storage provider initialisation failed (backend={backend}): {exc}. "
            "Layers 1+2 are S3-only — no filesystem fallback."
        ) from exc


# Backwards-compatibility alias for one release — same behaviour as
# the renamed function above. Drop in the follow-up PR after the grep
# audit confirms zero non-test callers.
_create_minio_client = _create_object_storage_provider


@log_call(logger=logger)
def _register_memory_services(settings: Settings, pg_factory: PostgresFactory) -> None:
    """Register all 4 memory layer services + context builder (ADR-018, ADR-027).

    Layers 1 + 2 are **always object-store-backed** — MinIO by default
    (laptop/homelab/k3s) or AWS S3 on EKS. The backend is selected by
    ``settings.object_storage_backend``; no filesystem fallback
    (``feedback_storage_always_s3``).
    """
    object_store = _create_object_storage_provider(settings)
    effective_bucket = (
        settings.aws_bucket
        if settings.object_storage_backend == "aws"
        else settings.minio_shared_bucket
    )
    # ADR-062 Phase B (WU-B1) — mirrors ``effective_bucket`` above for the
    # per-user private tier. Laptop/MinIO default: ``minio_private_bucket``
    # ("memory-private"). AWS value + bucket/IAM provisioning deferred to
    # the cloud follow-up ([[#417]]); ``_create_object_storage_provider``
    # already fails startup fast if the AWS backend is selected without it.
    effective_private_bucket = (
        settings.aws_private_bucket
        if settings.object_storage_backend == "aws"
        else settings.minio_private_bucket
    )
    container._instances["object_storage"] = object_store

    # Backlog #15 — shared cross-replica listing cache. Redis-backed in
    # production so a write's ``invalidate_cache()`` is coherent across all
    # replicas (replicaCount: 3); a missed invalidation self-heals after the
    # TTL. Fail-open to a fresh S3 read on any Redis error.
    from audittrace.services.layer_cache import get_layer_cache

    layer_cache = get_layer_cache()

    episodic: EpisodicService = S3EpisodicService(
        minio_client=object_store,
        bucket=effective_bucket,
        private_bucket=effective_private_bucket,
        prefix="episodic/",
        cache=layer_cache,
        cache_ttl_seconds=settings.memory_cache_ttl,
    )
    procedural: ProceduralService = S3ProceduralService(
        minio_client=object_store,
        bucket=effective_bucket,
        private_bucket=effective_private_bucket,
        prefix="procedural/",
        cache=layer_cache,
        cache_ttl_seconds=settings.memory_cache_ttl,
    )
    logger.info(
        "Memory layers 1+2: %s-backed (corpus bucket=%s, private bucket=%s)",
        settings.object_storage_backend,
        effective_bucket,
        effective_private_bucket,
    )

    conversational = PostgresConversationalService(
        session_factory=pg_factory.get_session_factory(),
    )

    # WU-1 (Sovereign-Attach EPIC) — the `session` layer's backing store.
    # Postgres-only (no S3 tier, no corpus): see
    # services/session_memory.py's module docstring for the rationale.
    session_memory: SessionMemoryService = PostgresSessionMemoryService(
        session_factory=pg_factory.get_session_factory(),
    )

    # WU-1 (MongoDB-elimination EPIC) — the console-conversations store's
    # backing service (Postgres RLS-isolated, migration 023). Same
    # session factory as conversational/session_memory above.
    console_conversations: ConsoleConversationsService = (
        PostgresConsoleConversationsService(
            session_factory=pg_factory.get_session_factory(),
        )
    )

    # WU-presets (MongoDB-elimination EPIC) — the console-presets store's
    # backing service (Postgres RLS-isolated, migration 024). Same
    # session factory as console_conversations above.
    console_presets: ConsolePresetsService = PostgresConsolePresetsService(
        session_factory=pg_factory.get_session_factory(),
    )

    # WU-prompts (MongoDB-elimination EPIC) — the console-prompts
    # store's backing service (Postgres RLS-isolated, migration 025).
    # Same session factory as console_presets above.
    console_prompts: ConsolePromptsService = PostgresConsolePromptsService(
        session_factory=pg_factory.get_session_factory(),
    )

    # Chat-Projects domain (MongoDB-elimination EPIC) — the console-
    # chat-projects store's backing service (Postgres RLS-isolated,
    # migration 026). Same session factory as console_prompts above.
    console_chat_projects: ConsoleChatProjectsService = (
        PostgresConsoleChatProjectsService(
            session_factory=pg_factory.get_session_factory(),
        )
    )

    # Files-metadata domain (MongoDB-elimination EPIC) — the
    # console-files store's backing service (Postgres RLS-isolated,
    # migration 027). Same session factory as console_chat_projects
    # above.
    console_files: ConsoleFilesService = PostgresConsoleFilesService(
        session_factory=pg_factory.get_session_factory(),
    )

    # Agents domain (MongoDB-elimination EPIC) — the console-agents
    # store's backing service (Postgres RLS-isolated, migration 028).
    # Same session factory as console_files above.
    console_agents: ConsoleAgentsService = PostgresConsoleAgentsService(
        session_factory=pg_factory.get_session_factory(),
    )

    # Conversation-Tags domain (MongoDB-elimination EPIC) — the
    # console-conversation-tags store's backing service (Postgres
    # RLS-isolated, migration 029). Same session factory as
    # console_agents above.
    console_conversation_tags: ConsoleConversationTagsService = (
        PostgresConsoleConversationTagsService(
            session_factory=pg_factory.get_session_factory(),
        )
    )

    # Tool-Favorites domain (MongoDB-elimination EPIC) — the
    # console-tool-favorites store's backing service (Postgres
    # RLS-isolated, migration 030). Same session factory as
    # console_conversation_tags above.
    console_tool_favorites: ConsoleToolFavoritesService = (
        PostgresConsoleToolFavoritesService(
            session_factory=pg_factory.get_session_factory(),
        )
    )

    # ACL domain (Sovereign Authorization Layer EPIC, WU-1 — READ PATH
    # ONLY, migration 031). Same session factory as console_tool_
    # favorites above. No write method exists yet (WU-2).
    console_acl: ConsoleAclEntriesService = PostgresConsoleAclEntriesService(
        session_factory=pg_factory.get_session_factory(),
    )

    # Memory-layer manifest (CRUD backoffice — migration 009 + the
    # /memory/<layer> REST endpoints). Postgres-backed; same session
    # factory as conversational since the table is in the same DB.
    # Constructed BEFORE the semantic service so it can be threaded into
    # ChromaSemanticService below (ADR-062 §6 / WU-A5 — recall consults
    # the manifest's soft-delete tombstone).
    memory_manifest = MemoryManifestService(
        session_factory=pg_factory.get_session_factory(),
    )

    # Semantic service needs ChromaDB client — lazy-resolve via container
    chroma_client = container.get_instance("chromadb")
    semantic = ChromaSemanticService(
        client=chroma_client,
        default_collections=list(DEFAULT_RECALL_COLLECTIONS),
        # ADR-047 — vectors computed on the dedicated nomic embed server.
        embed_url=settings.embed_url,
        embed_model=settings.embed_model,
        # ADR-062 §6 (WU-A5) — recall honours the manifest soft-delete
        # tombstone; see ChromaSemanticService._filter_soft_deleted.
        manifest=memory_manifest,
        # LC-5 — llama endpoint isolation locks.
        embed_api_key=settings.embed_api_key,
    )

    context_builder = DefaultContextBuilder(
        episodic=episodic,
        procedural=procedural,
        conversational=conversational,
        semantic=semantic,
        manifest=memory_manifest,
    )

    container._instances["episodic"] = episodic
    container._instances["procedural"] = procedural
    container._instances["conversational"] = conversational
    container._instances["semantic"] = semantic
    container._instances["session_memory"] = session_memory
    container._instances["console_conversations"] = console_conversations
    container._instances["console_presets"] = console_presets
    container._instances["console_prompts"] = console_prompts
    container._instances["console_chat_projects"] = console_chat_projects
    container._instances["console_files"] = console_files
    container._instances["console_agents"] = console_agents
    container._instances["console_conversation_tags"] = console_conversation_tags
    container._instances["console_tool_favorites"] = console_tool_favorites
    container._instances["console_acl"] = console_acl
    container._instances["memory_manifest"] = memory_manifest
    container._instances["context_builder"] = context_builder

    # PAdES trust store (ADR-052) — Provider/Builder pair, settings-
    # selected. The Provider is the storage layer (where the PEM
    # lives — default S3/MinIO); the Builder is the sourcing layer
    # (where the PEM comes from — default EU LOTL via pyhanko[etsi]).
    container._instances["trust_store_provider"] = _build_trust_store_provider(
        settings, object_store, effective_bucket
    )
    container._instances["trust_store_builder"] = _build_trust_store_builder(settings)


def _build_trust_store_provider(
    settings: Settings, object_store: Any, bucket: str
) -> TrustStoreProvider:
    """Resolve ``AUDITTRACE_PDF_TRUST_STORE_PROVIDER`` to a Provider.

    Extracted from ``register_default_dependencies`` so the selection can be
    tested without booting the whole container — that function performs real
    network I/O (ChromaDB, embedder) before it reaches this point, which made
    these config branches unreachable from a unit test. Mirrors the shape of
    ``_build_inner_builder`` below.
    """
    if settings.pdf_trust_store_provider == "s3":
        return S3TrustStoreProvider(
            minio_client=object_store,
            bucket=bucket,
            pem_key=settings.pdf_trust_store_s3_key,
        )
    if settings.pdf_trust_store_provider == "file":
        # Pre-ADR-052 backwards-compat: when the operator points
        # AUDITTRACE_PDF_SIGNATURE_TRUST_STORE at a Vault-Agent-mounted
        # PEM file, the validator picks that up directly — the
        # Provider is effectively bypassed. We register the Mock
        # so DI shape is uniform; load() raises FileNotFoundError
        # when called, which the validator handles by falling back
        # to certifi.
        return MockTrustStoreProvider()
    raise RuntimeError(
        f"Unknown AUDITTRACE_PDF_TRUST_STORE_PROVIDER="
        f"{settings.pdf_trust_store_provider!r}; expected one of "
        f"'s3', 'file' (per ADR-052 §2)."
    )


def _build_trust_store_builder(settings: Settings) -> TrustStoreBuilder:
    """Resolve ``AUDITTRACE_PDF_TRUST_STORE_BUILDER`` to a Builder.

    Extracted alongside ``_build_trust_store_provider`` for the same reason.
    """
    builder_kind = settings.pdf_trust_store_builder
    if builder_kind != "composite":
        return _build_inner_builder(builder_kind, settings)

    # ADR-053 — compose multiple jurisdictional builders so the bundle
    # covers EU + CH (and any future programs) in one refresh cycle.
    names = [
        n.strip()
        for n in settings.pdf_trust_store_composite_builders.split(",")
        if n.strip()
    ]
    if not names:
        raise RuntimeError(
            "AUDITTRACE_PDF_TRUST_STORE_BUILDER=composite requires "
            "AUDITTRACE_PDF_TRUST_STORE_COMPOSITE_BUILDERS to be a "
            "non-empty comma-separated list (e.g. 'eu_lotl,swiss_tsl')."
        )
    return CompositeTrustStoreBuilder(
        [_build_inner_builder(n, settings) for n in names]
    )


def _build_inner_builder(name: str, settings: Settings) -> TrustStoreBuilder:
    """Resolve a single builder name to a TrustStoreBuilder instance.
    Used both directly (when ``pdf_trust_store_builder`` is a single
    name) and from the composite resolution path (ADR-053)."""
    if name == "eu_lotl":
        return EuLotlTrustStoreBuilder()
    if name == "swiss_tsl":
        return SwissTslTrustStoreBuilder(
            tslo_cert_path=settings.pdf_trust_store_swiss_tslo_cert_path
        )
    if name == "static":
        if not settings.pdf_trust_store_static_dir:
            raise RuntimeError(
                "trust-store builder 'static' requires "
                "AUDITTRACE_PDF_TRUST_STORE_STATIC_DIR to be set "
                "(directory of operator-supplied .pem/.crt files)."
            )
        return StaticTrustStoreBuilder(settings.pdf_trust_store_static_dir)
    raise RuntimeError(
        f"Unknown trust-store builder name: {name!r}. Expected one of "
        f"{{'eu_lotl', 'swiss_tsl', 'static'}} (per ADR-052 §3 + ADR-053)."
    )


@log_call(logger=logger)
def get_chromadb() -> Any:
    """Get ChromaDB client instance (dependency injection)."""
    return cast(Any, container.get_instance("chromadb"))


@log_call(logger=logger)
def get_chromadb_factory() -> ChromaDBFactory:
    return cast(ChromaDBFactory, container.get_factory("chromadb"))


@log_call(logger=logger)
def get_postgres_factory() -> PostgresFactory:
    """Get PostgreSQL factory (dependency injection)."""
    return cast(PostgresFactory, container._instances["postgres_factory"])


@log_call(logger=logger)
def get_context_builder(
    user: UserContext = Depends(require_user),
) -> ContextBuilderService:
    """Return a per-request context builder with user-scoped layers.

    DESIGN §16 Phase 4 + ADR-062 Phase B (WU-B1). The conversational
    service is a shared singleton (its per-user isolation is enforced at
    the service layer via Postgres RLS from migration 005 — no wrapper
    needed, RLS reads ``app.current_user_id`` set per-request elsewhere).
    Episodic, procedural, and semantic each get a request-scoped wrapper
    (``UserScopedEpisodicService`` / ``UserScopedProceduralService`` /
    ``UserScopedSemanticService``) bound to the caller's ``UserContext``:
    episodic/procedural now read/write a real per-user private tier
    (``memory-private/{jwt.sub}/...`` — ADR-062 §2/§3) and ChromaDB has no
    native RLS equivalent, so both need the same "isolation by
    construction" property the semantic wrapper pioneered — the bound
    identity cannot be overridden by a per-call argument, so a bug that
    threads the wrong (or an admin) context elsewhere in the code cannot
    leak another caller's private tier.

    One new ``DefaultContextBuilder`` instance is built per request. The
    three underlying shared services are referenced by identity (no copy)
    inside their wrappers; the conversational slot is unwrapped.
    """
    shared_episodic = container._instances["episodic"]
    shared_procedural = container._instances["procedural"]
    conversational = container._instances["conversational"]
    shared_semantic = container._instances["semantic"]

    scoped_episodic = UserScopedEpisodicService(
        inner=shared_episodic, user_context=user
    )
    scoped_procedural = UserScopedProceduralService(
        inner=shared_procedural, user_context=user
    )
    scoped_semantic = UserScopedSemanticService(
        inner=shared_semantic, user_context=user
    )
    return DefaultContextBuilder(
        episodic=scoped_episodic,
        procedural=scoped_procedural,
        conversational=conversational,
        semantic=scoped_semantic,
        manifest=container._instances["memory_manifest"],
    )


@log_call(logger=logger)
def get_episodic_service() -> EpisodicService:
    """Get episodic memory service (dependency injection)."""
    return cast(EpisodicService, container._instances["episodic"])


@log_call(logger=logger)
def get_conversational_service() -> ConversationalService:
    """Get conversational memory service (dependency injection)."""
    return cast(ConversationalService, container._instances["conversational"])


@log_call(logger=logger)
def get_session_memory_service() -> SessionMemoryService:
    """Get the ``session`` memory-layer service (dependency injection).

    WU-1 (Sovereign-Attach EPIC) — the ephemeral, per-user, Postgres-only
    layer ``/memory/upload?layer=session`` writes through
    (``routes/memory.py::_write_layer_private``).
    """
    return cast(SessionMemoryService, container._instances["session_memory"])


@log_call(logger=logger)
def get_console_conversations_service() -> ConsoleConversationsService:
    """Get the console-conversations service (dependency injection).

    WU-1 (MongoDB-elimination EPIC) — the RLS-isolated store
    ``routes/console_conversations.py`` writes/reads through.
    """
    return cast(
        ConsoleConversationsService, container._instances["console_conversations"]
    )


@log_call(logger=logger)
def get_console_presets_service() -> ConsolePresetsService:
    """Get the console-presets service (dependency injection).

    WU-presets (MongoDB-elimination EPIC) — the RLS-isolated store
    ``routes/console_presets.py`` writes/reads through.
    """
    return cast(ConsolePresetsService, container._instances["console_presets"])


@log_call(logger=logger)
def get_console_prompts_service() -> ConsolePromptsService:
    """Get the console-prompts service (dependency injection).

    WU-prompts (MongoDB-elimination EPIC) — the RLS-isolated store
    ``routes/console_prompts.py`` writes/reads through.
    """
    return cast(ConsolePromptsService, container._instances["console_prompts"])


@log_call(logger=logger)
def get_console_chat_projects_service() -> ConsoleChatProjectsService:
    """Get the console-chat-projects service (dependency injection).

    Chat-Projects domain (MongoDB-elimination EPIC) — the RLS-isolated
    store ``routes/console_chat_projects.py`` writes/reads through.
    """
    return cast(
        ConsoleChatProjectsService, container._instances["console_chat_projects"]
    )


@log_call(logger=logger)
def get_console_files_service() -> ConsoleFilesService:
    """Get the console-files service (dependency injection).

    Files-metadata domain (MongoDB-elimination EPIC) — the RLS-isolated
    store ``routes/console_files.py`` writes/reads through.
    """
    return cast(ConsoleFilesService, container._instances["console_files"])


@log_call(logger=logger)
def get_console_agents_service() -> ConsoleAgentsService:
    """Get the console-agents service (dependency injection).

    Agents domain (MongoDB-elimination EPIC) — the RLS-isolated store
    ``routes/console_agents.py`` writes/reads through.
    """
    return cast(ConsoleAgentsService, container._instances["console_agents"])


@log_call(logger=logger)
def get_console_conversation_tags_service() -> ConsoleConversationTagsService:
    """Get the console-conversation-tags service (dependency injection).

    Conversation-Tags domain (MongoDB-elimination EPIC) — the
    RLS-isolated store ``routes/console_conversation_tags.py``
    writes/reads through.
    """
    return cast(
        ConsoleConversationTagsService,
        container._instances["console_conversation_tags"],
    )


@log_call(logger=logger)
def get_console_tool_favorites_service() -> ConsoleToolFavoritesService:
    """Get the console-tool-favorites service (dependency injection).

    Tool-Favorites domain (MongoDB-elimination EPIC) — the RLS-isolated
    store ``routes/console_tool_favorites.py`` writes/reads through.
    """
    return cast(
        ConsoleToolFavoritesService,
        container._instances["console_tool_favorites"],
    )


@log_call(logger=logger)
def get_console_acl_service() -> ConsoleAclEntriesService:
    """Get the console-ACL service (dependency injection).

    Sovereign Authorization Layer EPIC, WU-1 (READ PATH ONLY) — the
    RLS-isolated store ``routes/console_acl.py`` reads through. No
    write path exists yet (WU-2).
    """
    return cast(ConsoleAclEntriesService, container._instances["console_acl"])


@log_call(logger=logger)
def get_procedural_service() -> ProceduralService:
    """Get procedural memory service (dependency injection). Added by
    ADR-025 Phase 2 so the ``recall_skills`` memory tool handler can
    resolve the service without touching container internals."""
    return cast(ProceduralService, container._instances["procedural"])


@log_call(logger=logger)
def get_semantic_service() -> SemanticService:
    """Get semantic memory service (dependency injection). Added by
    ADR-025 Phase 2 so the ``recall_semantic`` memory tool handler can
    resolve the service without touching container internals."""
    return cast(SemanticService, container._instances["semantic"])


@log_call(logger=logger)
def get_memory_manifest_service() -> MemoryManifestService:
    """Get memory-layer manifest service (CRUD backoffice — migration 009).
    Backs the /memory/<layer> REST endpoints' authorship + timestamps +
    soft-delete bookkeeping."""
    return cast(MemoryManifestService, container._instances["memory_manifest"])


@log_call(logger=logger)
def get_trust_store_provider() -> TrustStoreProvider:
    """Get the PAdES trust-store Provider (ADR-052 §2). Default
    ``S3TrustStoreProvider`` reads/writes a PEM bundle from MinIO at
    the configured ``pdf_trust_store_s3_key``. Tests use
    ``MockTrustStoreProvider``."""
    return cast(TrustStoreProvider, container._instances["trust_store_provider"])


@log_call(logger=logger)
def get_trust_store_builder() -> TrustStoreBuilder:
    """Get the PAdES trust-store Builder (ADR-052 §3). Default
    ``EuLotlTrustStoreBuilder`` walks the EU LOTL via pyhanko[etsi].
    ``StaticTrustStoreBuilder`` (operator-supplied PEM directory) is
    the offline alternative."""
    return cast(TrustStoreBuilder, container._instances["trust_store_builder"])


@log_call(logger=logger)
def set_test_mode() -> None:
    """Set container to test mode with mock dependencies."""
    container.register_factory("chromadb", MockChromaDBFactory())
    container._instances.clear()
    _register_mock_memory_services()


@log_call(logger=logger)
def _register_mock_memory_services() -> None:
    """Register mock memory services for testing (ADR-018)."""
    episodic = MockEpisodicService()
    procedural = MockProceduralService()
    conversational = MockConversationalService()
    semantic = MockSemanticService()
    session_memory = MockSessionMemoryService()
    console_conversations = MockConsoleConversationsService()
    console_presets = MockConsolePresetsService()
    console_prompts = MockConsolePromptsService()
    console_chat_projects = MockConsoleChatProjectsService()
    console_files = MockConsoleFilesService()
    console_agents = MockConsoleAgentsService()
    console_conversation_tags = MockConsoleConversationTagsService()
    console_tool_favorites = MockConsoleToolFavoritesService()
    console_acl = MockConsoleAclEntriesService()
    memory_manifest = MockMemoryManifestService()
    context_builder = DefaultContextBuilder(
        episodic=episodic,
        procedural=procedural,
        conversational=conversational,
        semantic=semantic,
        manifest=memory_manifest,
    )
    container._instances["episodic"] = episodic
    container._instances["procedural"] = procedural
    container._instances["conversational"] = conversational
    container._instances["semantic"] = semantic
    container._instances["session_memory"] = session_memory
    container._instances["console_conversations"] = console_conversations
    container._instances["console_presets"] = console_presets
    container._instances["console_prompts"] = console_prompts
    container._instances["console_chat_projects"] = console_chat_projects
    container._instances["console_files"] = console_files
    container._instances["console_agents"] = console_agents
    container._instances["console_conversation_tags"] = console_conversation_tags
    container._instances["console_tool_favorites"] = console_tool_favorites
    container._instances["console_acl"] = console_acl
    container._instances["memory_manifest"] = memory_manifest
    container._instances["context_builder"] = context_builder
    # ADR-052 — Mock trust store + Static builder pointed at a
    # non-existent dir for unit-test isolation (integration tests
    # override these with explicit fixtures).
    container._instances["trust_store_provider"] = MockTrustStoreProvider()
    container._instances["trust_store_builder"] = StaticTrustStoreBuilder(
        directory="/tmp/audittrace-test-trust-store-empty"
    )


@log_call(logger=logger)
def reset_container() -> None:
    """Reset container state (useful for tests)."""
    container._factories.clear()
    container._instances.clear()


def create_test_container() -> DependencyContainer:
    """Create a fresh test container with mock dependencies."""
    test_container = DependencyContainer()
    test_container.register_factory("chromadb", MockChromaDBFactory())
    # Register mock memory services on the test container
    episodic = MockEpisodicService()
    procedural = MockProceduralService()
    conversational = MockConversationalService()
    semantic = MockSemanticService()
    memory_manifest = MockMemoryManifestService()
    context_builder = DefaultContextBuilder(
        episodic=episodic,
        procedural=procedural,
        conversational=conversational,
        semantic=semantic,
        manifest=memory_manifest,
    )
    test_container._instances["episodic"] = episodic
    test_container._instances["procedural"] = procedural
    test_container._instances["conversational"] = conversational
    test_container._instances["semantic"] = semantic
    test_container._instances["memory_manifest"] = memory_manifest
    test_container._instances["context_builder"] = context_builder
    # ADR-052 — Mock trust store + Static builder pointed at a
    # non-existent dir (tests that exercise the refresh path
    # override these with explicit fixtures).
    test_container._instances["trust_store_provider"] = MockTrustStoreProvider()
    test_container._instances["trust_store_builder"] = StaticTrustStoreBuilder(
        directory="/tmp/audittrace-test-trust-store-empty"
    )
    # In-memory PostgreSQL factory so persistence side-effects work in tests
    pg_factory = InMemoryPostgresFactory()
    test_container._instances["postgres_factory"] = pg_factory
    # WU-1 (Sovereign-Attach EPIC) — real Postgres-backed session-memory
    # service (not a mock): the acceptance tests exercise the actual
    # write + explicit-user_id-filter isolation logic through the route
    # layer, and InMemoryPostgresFactory (aiosqlite) is already wired
    # above for exactly this purpose (same pattern PostgresConversationalService
    # would use if this container wired it directly).
    test_container._instances["session_memory"] = PostgresSessionMemoryService(
        session_factory=pg_factory.get_session_factory(),
    )
    # WU-1 (MongoDB-elimination EPIC) — same rationale as session_memory
    # above: the real Postgres-backed service (not a mock), so route-
    # layer acceptance tests exercise the actual explicit-user_sub-filter
    # isolation logic, backed by the same InMemoryPostgresFactory.
    test_container._instances["console_conversations"] = (
        PostgresConsoleConversationsService(
            session_factory=pg_factory.get_session_factory(),
        )
    )
    # WU-presets (MongoDB-elimination EPIC) — same rationale as
    # console_conversations above.
    test_container._instances["console_presets"] = PostgresConsolePresetsService(
        session_factory=pg_factory.get_session_factory(),
    )
    # WU-prompts (MongoDB-elimination EPIC) — same rationale as
    # console_presets above.
    test_container._instances["console_prompts"] = PostgresConsolePromptsService(
        session_factory=pg_factory.get_session_factory(),
    )
    # Chat-Projects domain (MongoDB-elimination EPIC) — same rationale
    # as console_prompts above.
    test_container._instances["console_chat_projects"] = (
        PostgresConsoleChatProjectsService(
            session_factory=pg_factory.get_session_factory(),
        )
    )
    # Files-metadata domain (MongoDB-elimination EPIC) — same rationale
    # as console_chat_projects above.
    test_container._instances["console_files"] = PostgresConsoleFilesService(
        session_factory=pg_factory.get_session_factory(),
    )
    # Agents domain (MongoDB-elimination EPIC) — same rationale as
    # console_files above.
    test_container._instances["console_agents"] = PostgresConsoleAgentsService(
        session_factory=pg_factory.get_session_factory(),
    )
    # Conversation-Tags domain (MongoDB-elimination EPIC) — same
    # rationale as console_agents above.
    test_container._instances["console_conversation_tags"] = (
        PostgresConsoleConversationTagsService(
            session_factory=pg_factory.get_session_factory(),
        )
    )
    # Tool-Favorites domain (MongoDB-elimination EPIC) — same rationale
    # as console_conversation_tags above.
    test_container._instances["console_tool_favorites"] = (
        PostgresConsoleToolFavoritesService(
            session_factory=pg_factory.get_session_factory(),
        )
    )
    # ACL domain (Sovereign Authorization Layer EPIC, WU-1) — same
    # rationale as console_tool_favorites above.
    test_container._instances["console_acl"] = PostgresConsoleAclEntriesService(
        session_factory=pg_factory.get_session_factory(),
    )
    return test_container
