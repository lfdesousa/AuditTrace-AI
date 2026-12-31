"""Authentication middleware for audittrace-server.

Two FastAPI dependencies live here, both backed by the same Keycloak
JWKS validation logic:

- ``require_scope`` (ADR-022, ADR-023): legacy entry point that returns
  the raw JWT payload as a dict. Used by existing routes today. Kept
  for backwards compatibility while routes migrate to ``require_user``.

- ``require_user`` (ADR-026 §15): the typed
  identity resolution path. Hot path is a Redis-backed cache lookup
  by ``sha256(token)``; cold path validates the JWT against the
  Keycloak JWKS endpoint and writes the resulting ``UserContext`` to
  the cache. When ``AUDITTRACE_AUTH_REQUIRED=false`` (the default
  during the multi-user migration window), returns a sentinel
  ``UserContext`` with full admin scopes so existing tests and dev
  workflows keep working unchanged.

The §15 refactor removed the local ``users`` table and the PAT model;
identity is now delegated entirely to Keycloak.
"""

import asyncio
import logging
import time
from typing import Any, cast

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.security import (
    OAuth2AuthorizationCodeBearer,
    SecurityScopes,
)
from jose import JWTError
from jose.exceptions import JWKError
from starlette.requests import HTTPConnection

from audittrace.config import get_settings
from audittrace.db.rls import set_current_user_id
from audittrace.identity import (
    UserContext,
    get_token_cache,
    hash_token,
    is_admin_scope,
    register_request_secret,
    sentinel_user_context,
)
from audittrace.logging_config import log_call
from audittrace.realm_keys import decode, select, token_kid

logger = logging.getLogger(__name__)

# JWKS cache: {"keys": [...], "fetched_at": timestamp}.
# TTL comes from ``Settings.jwks_cache_ttl_seconds`` (env
# ``AUDITTRACE_JWKS_CACHE_TTL_SECONDS``) — read on each cache check
# rather than baked in, so the operator can tune it without a redeploy.
_jwks_cache: dict[str, Any] = {}


# ── OAuth2 scope catalogue ─────────────────────────────────────────────────
#
# All scopes the API enforces, mapped to a one-line description. This
# dict is the single source of truth surfaced through the OpenAPI
# security scheme — Swagger UI shows the description next to each
# scope checkbox; the OpenAPI snapshot test (tests/test_openapi_drift.py)
# guards against drift between the catalogue and the realm definition.
#
# Adding a new scope: bump the realm in keycloak/realm-audittrace.json
# AND add it here; the Keycloak Job (configmap-memory-scopes-script)
# provisions the binding onto the user-facing clients.
ALL_SCOPES: dict[str, str] = {
    "audittrace:query": "Issue chat completions and inference queries",
    "audittrace:context": "Read context-builder output for a query",
    "audittrace:audit": "Read interactions, sessions, and tool-call audit rows",
    "audittrace:assessment:ingest": (
        "Record a security self-assessment as audit events (ADR-058 recursive "
        "self-audit); a write grant distinct from the broad :audit read scope"
    ),
    "audittrace:admin": (
        "Operator-grade administration: /memory/upload, /memory/index, "
        "hard-delete, configuration introspection. Optional scope on "
        "user-facing clients; never granted by default."
    ),
    "audittrace:index": "Trigger semantic-store reindex (legacy dev client)",
    "audittrace:web_search": (
        "Run a web search through the audit trail (POST /v1/web/search, B6). Held by "
        "the console client and the search exchange audience only; never by the "
        "restricted verification client (SC-09)."
    ),
    "memory:episodic:read": "Read episodic-layer (ADR-style) documents",
    "memory:episodic:write": "Create/update/delete episodic-layer documents",
    "memory:procedural:read": "Read procedural-layer (SKILL-style) documents",
    "memory:procedural:write": "Create/update/delete procedural-layer documents",
    "memory:semantic:read": "Read semantic-layer (vector) documents",
    "memory:semantic:write": "Create/update/delete semantic-layer documents",
    "memory:session:write": (
        "Create documents in the per-user EPHEMERAL session memory layer "
        "ONLY (WU-1, Sovereign-Attach EPIC) — NOT durable memory. Grants "
        "no access to episodic, procedural, semantic, or corpus layers. "
        "Promoting session content to a durable layer requires a "
        "separate durable memory:<layer>:write scope via the explicit "
        "promote action (deferred; WU-4)."
    ),
    "memory:session:read-own": (
        "Read your own recently attached files/notes from the per-user "
        "EPHEMERAL session memory layer (WU-5, Sovereign-Attach EPIC, "
        "same-turn recall — recall_attachments). Read-own only, same "
        "family as memory:conversational:read-own — grants no access to "
        "another user's session uploads, and no access to episodic, "
        "procedural, semantic, or corpus layers."
    ),
    "memory:decisions:write": (
        "Create/update/delete documents in the ``decisions`` ChromaDB "
        "collection (ADR/decision records — vector-searchable via "
        "/memory/index single-file mode and recall_semantic)."
    ),
    "memory:skills:write": (
        "Create/update/delete documents in the ``skills`` ChromaDB "
        "collection (SKILL/procedural records — vector-searchable via "
        "/memory/index single-file mode and recall_semantic)."
    ),
    # ── ADR-062 §4 — Layer 5 (Shared Corpus) granular scopes ────────────
    #
    # Distinct from the per-user memory:<layer>:* scopes above: these
    # govern the org-wide shared corpus, one read/write pair per recall
    # collection so a papers-ingester can hold e.g. only
    # memory:corpus:semantic:write while the Memory Curator holds
    # decisions + skills write (SDLC-ADR-002). Write is operator/
    # curator-tier — optional-only on operator clients, never granted
    # (default or optional) to end-user clients or to the reserved SC-09
    # audittrace-restricted client (WU-A3, project_restricted_client_sc09_reserved).
    "memory:corpus:images:write": (
        "Upload images into the shared corpus (POST /memory/images?tier=corpus). "
        "Curator-tier: never granted to end-user clients or audittrace-restricted."
    ),
    "memory:corpus:images:read": (
        "Read the shared-corpus images. Declared now; first enforced by a later "
        "work unit."
    ),
    "memory:corpus:decisions:read": (
        "Read the shared-corpus ``decisions`` collection (Layer 5, "
        "ADR-062 §4) — distinct from the per-user memory:semantic:read."
    ),
    "memory:corpus:decisions:write": (
        "Create/update/delete documents in the shared-corpus "
        "``decisions`` collection (Layer 5, ADR-062 §4). Operator/"
        "curator-tier; never granted by default."
    ),
    "memory:corpus:skills:read": (
        "Read the shared-corpus ``skills`` collection (Layer 5, "
        "ADR-062 §4) — distinct from the per-user memory:semantic:read."
    ),
    "memory:corpus:skills:write": (
        "Create/update/delete documents in the shared-corpus "
        "``skills`` collection (Layer 5, ADR-062 §4). Operator/"
        "curator-tier; never granted by default."
    ),
    "memory:corpus:semantic:read": (
        "Read the shared-corpus ``semantic`` collection (Layer 5, "
        "ADR-062 §4) — distinct from the per-user memory:semantic:read."
    ),
    "memory:corpus:semantic:write": (
        "Create/update/delete documents in the shared-corpus "
        "``semantic`` collection (Layer 5, ADR-062 §4). Operator/"
        "curator-tier; never granted by default."
    ),
    # Fourth collection (operator Q1, 2026-12-10; ADR-062 section 4 amended):
    # PDFs are indexed into ``ai_research_papers``, so a curator who publishes
    # one needs its own read/write pair, role-gated like the other three.
    "memory:corpus:ai_research_papers:read": (
        "Read the shared-corpus ``ai_research_papers`` collection (Layer 5, "
        "ADR-062 §4) — indexed PDFs; distinct from the per-user "
        "memory:semantic:read."
    ),
    "memory:corpus:ai_research_papers:write": (
        "Create/update/delete documents in the shared-corpus "
        "``ai_research_papers`` collection (Layer 5, ADR-062 §4). "
        "Operator/curator-tier; never granted by default."
    ),
    "memory:conversational:read-own": (
        "Read your own past conversations from the conversational layer"
    ),
    "memory:conversations:read-own": (
        "Read your own conversations + messages from the console-"
        "conversations store (WU-1, MongoDB-elimination EPIC) — the "
        "RLS-isolated, message-tree-shaped store backing LibreChat's "
        "sidebar/history. Distinct from memory:conversational:read-own, "
        "which reads the older per-session SUMMARY layer, not a message "
        "tree."
    ),
    "memory:conversations:write": (
        "Create/update/delete your own conversations + messages in the "
        "console-conversations store (WU-1, MongoDB-elimination EPIC). "
        "Grants no access to another user's conversations or messages "
        "(RLS-enforced) and no access to any other memory layer."
    ),
    "memory:presets:read-own": (
        "Read your own saved model/endpoint presets from the console-"
        "presets store (Mongo-repl WU-presets, MongoDB-elimination "
        "EPIC) — the RLS-isolated store backing LibreChat's saved "
        "presets. Grants no access to another user's presets or to any "
        "other memory layer."
    ),
    "memory:presets:write": (
        "Create/update/delete your own presets in the console-presets "
        "store (Mongo-repl WU-presets, MongoDB-elimination EPIC). "
        "Grants no access to another user's presets (RLS-enforced) and "
        "no access to any other memory layer."
    ),
    "memory:prompts:read-own": (
        "Read your own saved prompt groups + versions from the "
        "console-prompts store (Mongo-repl WU-prompts, MongoDB-"
        "elimination EPIC) — the RLS-isolated store backing "
        "LibreChat's saved prompts. Grants no access to another "
        "user's prompts or to any other memory layer."
    ),
    "memory:prompts:write": (
        "Create/update/delete your own prompt groups + versions in "
        "the console-prompts store (Mongo-repl WU-prompts, MongoDB-"
        "elimination EPIC). Grants no access to another user's "
        "prompts (RLS-enforced) and no access to any other memory "
        "layer."
    ),
    "memory:chat_projects:read-own": (
        "Read your own first-class chat-projects from the console-"
        "chat-projects store (Chat-Projects domain, MongoDB-elimination "
        "EPIC) — the RLS-isolated store backing LibreChat's chat-project "
        "groupings of conversations. Grants no access to another user's "
        "chat-projects or to any other memory layer."
    ),
    "memory:chat_projects:write": (
        "Create/update/delete your own chat-projects in the console-"
        "chat-projects store (Chat-Projects domain, MongoDB-elimination "
        "EPIC). Grants no access to another user's chat-projects "
        "(RLS-enforced) and no access to any other memory layer."
    ),
    "memory:files:read-own": (
        "Read your own file-metadata records (and batch-get-by-ids) "
        "from the console-files store (Files-metadata domain, "
        "MongoDB-elimination EPIC) — the RLS-isolated store backing "
        "LibreChat's file records. METADATA ONLY: the file bytes stay "
        "in object storage. Grants no access to another user's file "
        "records or to any other memory layer."
    ),
    "memory:files:write": (
        "Create/update/delete your own file-metadata records in the "
        "console-files store (Files-metadata domain, MongoDB-"
        "elimination EPIC). Grants no access to another user's file "
        "records (RLS-enforced), no access to any other memory layer, "
        "and no access to the file BYTES themselves (object storage is "
        "a separate concern)."
    ),
    "memory:agents:read-own": (
        "Read your own agents (and batch-get-by-ids) from the "
        "console-agents store (Agents domain, MongoDB-elimination EPIC) "
        "— the RLS-isolated store backing LibreChat's Agent records. "
        "Own-agents-only: sharing/marketplace is out of scope. Grants "
        "no access to another user's agents or to any other memory "
        "layer."
    ),
    "memory:agents:write": (
        "Create/update/delete your own agents in the console-agents "
        "store (Agents domain, MongoDB-elimination EPIC). Grants no "
        "access to another user's agents (RLS-enforced) and no access "
        "to any other memory layer."
    ),
    "memory:conversation_tags:read-own": (
        "Read your own conversation-tags from the "
        "console-conversation-tags store (Conversation-Tags domain, "
        "MongoDB-elimination EPIC) — the RLS-isolated store backing "
        "LibreChat's conversationTag records. Own-tags-only: sharing/"
        "marketplace is out of scope. Grants no access to another "
        "user's conversation-tags or to any other memory layer."
    ),
    "memory:conversation_tags:write": (
        "Create/update/delete your own conversation-tags in the "
        "console-conversation-tags store (Conversation-Tags domain, "
        "MongoDB-elimination EPIC). Grants no access to another user's "
        "conversation-tags (RLS-enforced) and no access to any other "
        "memory layer."
    ),
    "memory:tool_favorites:read-own": (
        "Read your own tool-favorites from the console-tool-favorites "
        "store (Tool-Favorites domain, MongoDB-elimination EPIC) — the "
        "RLS-isolated store backing LibreChat's ToolFavorite records. "
        "Own-favorites-only: sharing/marketplace is out of scope. "
        "Grants no access to another user's tool-favorites or to any "
        "other memory layer."
    ),
    "memory:tool_favorites:write": (
        "Add/remove your own tool-favorites in the console-tool-"
        "favorites store (Tool-Favorites domain, MongoDB-elimination "
        "EPIC), subject to the MAX_TOOL_FAVORITES per-user cap. Grants "
        "no access to another user's tool-favorites (RLS-enforced) and "
        "no access to any other memory layer."
    ),
    "memory:acl:read-own": (
        "Read effective permissions, accessible/public/sole-owned "
        "resource ids from the console-ACL store (Sovereign "
        "Authorization Layer EPIC, WU-1 — READ PATH ONLY) — the "
        "RLS-isolated store backing LibreChat's AclEntry records. "
        "Every answer is scoped to the CALLER's own resolved principal "
        "set (self + public); group principals are disabled at the "
        "schema level. This scope grants no write path (see "
        "memory:acl:write) and no access to any other memory layer."
    ),
    "memory:acl:write": (
        "Write ACL grants through the console-ACL routes (Sovereign "
        "Authorization Layer EPIC, WU-2c): grant, revoke, modify, bulk "
        "and expire-by-predicate on the CALLER's own resources. The "
        "database (RLS, migration 032) decides who may write — a "
        "non-owner is refused and the refusal is audited. Does not "
        "open the read routes (memory:acl:read-own) and grants no "
        "access to any other memory layer."
    ),
    "memory:upload:write": (
        "Upload bytes (PDFs, etc.) into the ingestion content-control "
        "pipeline (ADR-048). Distinct from memory:episodic:write because "
        "uploads land in a quarantine prefix the memory-server cannot "
        "read; promotion to episodic/papers/ happens only after a "
        "scanner verdict."
    ),
    "audittrace:scan:retrigger": (
        "Force a re-scan of an object in the ingestion content-control "
        "pipeline (ADR-048 operator surface). Admin-grade; never "
        "granted by default."
    ),
}


# ── OAuth2 security scheme (the actual scheme validate_jwt depends on) ─
#
# `OAuth2AuthorizationCodeBearer` is the OpenAPI-canonical security
# scheme: Swagger UI renders scope checkboxes per route, the spec
# emits ``security: [{audittrace-oauth2: [scope, ...]}]`` per
# operation, and clients that read the spec auto-discover the
# Keycloak authorization + token URLs.
#
# Authorization + token URLs point at the configured Keycloak realm.
# Browser-flow callers (audittrace-webui client, ADR-042) use these
# URLs directly. OpenCode / device-flow callers (ADR-032) go through
# the Device Authorization Grant instead, but their tokens carry the
# same bearer shape — `validate_jwt` accepts either flow because it
# only inspects the JWT, not the issuance path.
#
# Module-level instance so `Depends(oauth2_scheme)` works without a
# wrapper function. ``get_settings()`` is cached and always
# resolvable at import time in normal env-var setups; tests that
# override Settings can patch ``audittrace.auth.oauth2_scheme`` if
# they need a different issuer URL in the spec.
class _RegisteringOAuth2Scheme(OAuth2AuthorizationCodeBearer):
    """OAuth2 scheme that registers the bearer value before returning it.

    SEC-JWT-IN-LANGFUSE-SPAN D3 — the request-credential registry's single
    entry point. ``OAuth2AuthorizationCodeBearer.__call__`` is async and
    extracts the raw bearer value from the ``Authorization`` header; this
    subclass registers that value in the request-scoped ContextVar
    (``audittrace.identity.register_request_secret``) BEFORE returning it
    to the caller. Because ``Depends(oauth2_scheme)`` resolution happens
    before the dependant function body runs, the value is registered
    strictly earlier than any ``@log_call`` target — including
    ``require_user`` itself — can observe it in the same task, so
    ``logging_config.scrub_text`` can redact it by value equality from
    every argument, return value, nested structure and exception message
    for the rest of the request (G3).

    No new header-reading path is introduced: this only renames the
    existing extraction already performed by the base class's ``__call__``.
    """

    async def __call__(self, request: HTTPConnection) -> str | None:
        # fastapi <= 0.143.0 types the base __call__ as Request, >= 0.144.0 as
        # HTTPConnection (measured on oauth2.py); Request is a subclass so
        # this cast is sound on both
        # and the base only reads request.headers (present on HTTPConnection).
        token = await super().__call__(cast(Request, request))
        if token:
            register_request_secret(token)
        return token


def _build_oauth2_scheme() -> _RegisteringOAuth2Scheme:
    settings = get_settings()
    base = settings.keycloak_issuer
    return _RegisteringOAuth2Scheme(
        authorizationUrl=f"{base}/protocol/openid-connect/auth",
        tokenUrl=f"{base}/protocol/openid-connect/token",
        scopes=ALL_SCOPES,
        auto_error=False,
        scheme_name="audittrace-oauth2",
    )


oauth2_scheme = _build_oauth2_scheme()


def _decode_jwt_with_allowed_issuers(
    token: str,
    keys: Any,
    audience: str,
    primary_issuer: str,
    extra_issuers: list[str],
) -> dict[str, Any]:
    """Decode + validate a JWT accepting one of several ``iss`` values.

    python-jose's ``jwt.decode`` only accepts a single ``issuer``
    string. ADR-032 introduces Device-Flow tokens that ride the
    Traefik-exposed URL and therefore carry a different ``iss`` even
    though they are signed by the same Keycloak. Decoding without
    enforcing ``issuer`` and then cross-checking against the union
    set keeps both flows working from one validation path.
    """
    # Only the realm key the token names, and only a key published for RS256
    # signing, may verify it; ``exp`` is required (audittrace.realm_keys).
    # The issuer check is handled below against the union set.
    try:
        payload = decode(token, select(list(keys), token_kid(token)), audience=audience)
    except (JWKError, ValueError, TypeError) as exc:
        # python-jose does not wrap these (measured): a realm key it cannot
        # build, or a claim of a type it cannot compare. The token was not
        # verified, so it is refused like any other; never an escape (500).
        raise JWTError(f"realm keys or claims unusable: {type(exc).__name__}") from exc
    token_iss = payload.get("iss")
    allowed = {primary_issuer, *(extra_issuers or [])}
    if not isinstance(token_iss, str) or token_iss not in allowed:
        raise JWTError(
            f"Invalid issuer {token_iss!r}; expected one of {sorted(allowed)!r}"
        )
    return payload


def _unverified_kid(token: str) -> str | None:
    """The kid a token names, or ``None`` (also for a token that cannot be
    read: the decode that follows refuses it)."""
    try:
        return token_kid(token)
    except JWTError:
        return None


_JWKS_FETCH_RETRIES = 3
_JWKS_FETCH_BACKOFF_BASE = 2.0  # seconds — exponential: 2, 4, 8


# One shared async client for the life of the process (PYTHON-ENGINEERING §2
# — reuse the connection pool, never construct per call). Lazily created so
# import stays side-effect-free for unit tests that never fetch JWKS. Mirrors
# ``services/embedder.py::_embed_client_singleton``.
_jwks_client: httpx.AsyncClient | None = None

# Single-flight lock so that when the JWKS cache is expired, only ONE
# coroutine performs the (potentially slow) fetch while concurrent callers
# await and then read the freshly-populated cache. Created lazily on first
# use — we must NOT bind an event loop at import time (asyncio.Lock() /
# get_event_loop() at module top-level would attach to the import-time loop
# and break under a different running loop).
_jwks_fetch_lock: asyncio.Lock | None = None


def _get_jwks_client() -> httpx.AsyncClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))
    return _jwks_client


def _get_jwks_fetch_lock() -> asyncio.Lock:
    global _jwks_fetch_lock
    if _jwks_fetch_lock is None:
        _jwks_fetch_lock = asyncio.Lock()
    return _jwks_fetch_lock


@log_call(logger=logger)
async def _fetch_jwks_keys(jwks_url: str) -> list[Any]:
    """Fetch public keys from Keycloak JWKS endpoint.

    Fully async (PYTHON-ENGINEERING §3): the HTTP call and the backoff sleep
    both yield the event loop, so a JWKS-cache miss never stalls concurrent
    requests (the whole point of #391). Retries with exponential backoff to
    handle the startup race where the memory-server is ready before Keycloak
    has finished initialising.
    """
    client = _get_jwks_client()
    last_exc: Exception | None = None
    for attempt in range(_JWKS_FETCH_RETRIES + 1):
        try:
            response = await client.get(jwks_url)
            response.raise_for_status()
            jwks = response.json()
            return list(jwks.get("keys", []))
        except (httpx.HTTPError, httpx.ConnectError) as exc:
            last_exc = exc
            if attempt < _JWKS_FETCH_RETRIES:
                delay = _JWKS_FETCH_BACKOFF_BASE ** (attempt + 1)
                logger.warning(
                    "JWKS fetch attempt %d/%d failed (%s), retrying in %.0fs",
                    attempt + 1,
                    _JWKS_FETCH_RETRIES + 1,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
    raise last_exc  # type: ignore[misc]


def _jwks_cache_fresh(now: float) -> bool:
    """True when the in-process JWKS cache is populated and within TTL."""
    return (
        "keys" in _jwks_cache
        and now - _jwks_cache.get("fetched_at", 0)
        < get_settings().jwks_cache_ttl_seconds
    )


async def _get_jwks_keys(jwks_url: str, kid: str | None = None) -> list[Any]:
    """Get JWKS keys with caching + single-flight.

    ``kid`` is the key a token names. When the cached set holds no signing key
    of that kid (the realm rotated), the set is fetched ONCE more: under the
    same single-flight lock, and at most once per
    ``jwks_refresh_min_interval_seconds`` counted from the last fetch of any
    kind, however many tokens ask. A refresh that fails leaves the cache as it
    was; the token is then refused like any token no realm key verifies.

    On a cache hit returns the cached keys without touching the network. On a
    miss, a single-flight lock collapses concurrent misses into ONE fetch: the
    winner fetches and populates the cache, the rest await the lock and then
    read the freshly-populated cache (double-checked locking) rather than each
    firing their own fetch (avoids the thundering herd against Keycloak).
    """
    keys = await _cached_or_fetched(jwks_url)
    if kid is None or select(keys, kid):
        return keys
    async with _get_jwks_fetch_lock():
        keys = list(_jwks_cache.get("keys", keys))  # a waiter ahead may have refreshed
        age = _monotonic() - _jwks_cache.get("fetched_monotonic", float("-inf"))
        if select(keys, kid) or age < get_settings().jwks_refresh_min_interval_seconds:
            return keys
        # Stamp before the fetch: a refresh that fails is bounded too.
        _jwks_cache["fetched_monotonic"] = _monotonic()
        try:
            keys = await _fetch_jwks_keys(jwks_url)
        except httpx.HTTPError as exc:
            logger.warning("JWKS refresh for an unknown kid failed: %s", exc)
            return list(_jwks_cache.get("keys", []))
        _store_jwks(keys)
        return list(keys)


# The clock the refresh bound is measured on; a module name so a test can step it.
_monotonic = time.monotonic


def _store_jwks(keys: list[Any]) -> None:
    _jwks_cache["keys"] = keys
    _jwks_cache["fetched_at"] = time.time()
    _jwks_cache["fetched_monotonic"] = _monotonic()


async def _cached_or_fetched(jwks_url: str) -> list[Any]:
    now = time.time()
    if _jwks_cache_fresh(now):
        return list(_jwks_cache["keys"])

    async with _get_jwks_fetch_lock():
        # Double-check inside the lock: a coroutine that waited on the lock
        # while the winner fetched must NOT re-fetch.
        now = time.time()
        if _jwks_cache_fresh(now):
            return list(_jwks_cache["keys"])

        keys = await _fetch_jwks_keys(jwks_url)
        _store_jwks(keys)
        return list(keys)


async def validate_jwt(
    security_scopes: SecurityScopes,
    token: str | None = Depends(oauth2_scheme),
) -> dict[str, Any]:
    """FastAPI Security dependency: JWT auth + per-route scope check.

    Usage in route handlers (this is the **OpenAPI-surfacing** form):

        @router.post("/something")
        def handler(
            _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:query"]),
        ):
            ...

    The ``security_scopes`` argument is filled by FastAPI from the
    ``scopes=[...]`` list on each ``Security()`` call. Each declared
    scope must be present in the JWT's ``scope`` claim or the request
    is rejected with 403. Per ADR-022 / ADR-023; OpenAPI scheme is
    declared via the module-level ``oauth2_scheme`` so generated specs
    show the OAuth2 authorization URL + per-operation required scopes
    (Swagger UI surfaces them as the lock-icon's checkbox list).

    The legacy ``Depends(require_scope("X"))`` form continues to work
    via the wrapper below for routes that haven't migrated yet.
    """
    settings = get_settings()

    # Auth bypass when disabled — unit-test default.
    if not settings.auth_enabled:
        return {}

    if not token:
        raise HTTPException(status_code=401, detail="Missing authentication token")

    try:
        keys = await _get_jwks_keys(
            settings.keycloak_jwks_url, kid=_unverified_kid(token)
        )
        payload = _decode_jwt_with_allowed_issuers(
            token,
            keys,
            audience=settings.jwt_audience,
            primary_issuer=settings.keycloak_issuer,
            extra_issuers=settings.keycloak_issuer_extras,
        )
    except JWTError as e:
        logger.warning("JWT validation failed: %s", e)
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    # Multi-scope check: every scope declared on the route must be
    # present in the token. ``SecurityScopes.scopes`` is the ordered
    # list FastAPI extracted from the route's ``Security(..., scopes=[...])``.
    token_scopes = set(payload.get("scope", "").split())
    missing = [s for s in security_scopes.scopes if s not in token_scopes]
    if missing:
        raise HTTPException(
            status_code=403,
            detail=f"Required scope: {missing[0]}"
            if len(missing) == 1
            else f"Required scopes: {missing!r}",
        )

    return dict(payload)


def require_scope(required_scope: str):  # type: ignore[no-untyped-def]
    """Backward-compatibility shim for legacy ``Depends(require_scope("X"))``.

    Returns a closure that calls :func:`validate_jwt` with a single
    declared scope. This preserves behaviour for routes and tests that
    haven't migrated to the explicit ``Security(validate_jwt, scopes=[...])``
    form. New routes should use ``Security`` directly so the required
    scopes appear in the generated OpenAPI spec — the closure-based
    factory is opaque to the schema generator.

    Usage (legacy):
        @router.get("/protected")
        async def endpoint(
            payload: dict[str, Any] = Depends(require_scope("audittrace:query")),
        ):
            ...
    """

    async def _validate(
        token: str | None = Depends(oauth2_scheme),
    ) -> dict[str, Any]:
        # Build a SecurityScopes manually since this path doesn't go
        # through FastAPI's Security() machinery.
        scopes_obj = SecurityScopes(scopes=[required_scope])
        return await validate_jwt(scopes_obj, token)

    return _validate


# ─────────────────────── Keycloak-delegated identity ────────────────────────
# ADR-026 §15. Identity comes from a Keycloak-issued
# JWT validated against the JWKS endpoint; the hot path is a Redis-backed
# token cache keyed on sha256(token).


_AGENT_MARKERS = ("opencode", "continue", "roocode", "curl", "httpx")


def _detect_agent_from_user_agent(ua: str) -> str:
    """Best-effort agent identification from the User-Agent header.

    Recorded in audit rows for forensics; not an authorization gate.
    Mirrors chat.py:_detect_source so audit values stay consistent
    across the proxy and the auth middleware.
    """
    ua_lower = (ua or "").lower()
    for marker in _AGENT_MARKERS:
        if marker in ua_lower:
            return marker
    return "opencode"  # default to the daily driver


# No input logging: ``token`` is the raw bearer token.
@log_call(logger=logger, include_input=False)
async def require_user(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
) -> UserContext:
    """Resolve the request's identity to a ``UserContext``.

    Two modes, gated by ``AUDITTRACE_AUTH_REQUIRED``:

    **Bypass (default).** No JWT validation, no cache lookup. Returns
    a sentinel UserContext with admin scopes; agent_type is derived
    from the User-Agent header for observability. Used during the
    multi-user migration window so existing routes and tests keep
    working unchanged.

    **Required.** Validates a Keycloak-issued JWT:

    1. Bearer header present
    2. ``token_hash = sha256(raw_token)`` — used as the cache key
    3. **Hot path** — ``TokenCache.get(token_hash)`` returns the
       previously-validated UserContext if present and not expired
    4. **Cold path** — JWT signature validated against Keycloak JWKS
       (cached for 5 min via ``_jwks_cache``); claims become the new
       UserContext; cache it under the token hash for the
       configured TTL or the JWT exp, whichever is shorter
    5. Return the UserContext

    No agent_type defense layer here (deferred — see §15.6 of the
    design doc). The agent_type is recorded for audit but is not an
    authorization gate when using Keycloak JWTs.

    Raises ``401`` for any token validation failure.
    """
    settings = get_settings()

    # ── Bypass mode ───────────────────────────────────────────────────
    if not settings.auth_required:
        agent = _detect_agent_from_user_agent(request.headers.get("user-agent") or "")
        ctx = sentinel_user_context(agent_type=agent)
        # Phase 4: bind the request-scoped ContextVar so any downstream
        # DB query sees SENTINEL_SUBJECT via set_config. Postgres RLS
        # policies then evaluate against that.
        set_current_user_id(ctx.user_id)
        return ctx

    # ── Required mode ─────────────────────────────────────────────────
    if not token:
        raise HTTPException(status_code=401, detail="Missing authentication token")

    raw_token = token
    token_hash_value = hash_token(raw_token)

    # Hot path: cache hit returns sub-millisecond
    cache = get_token_cache()
    cached = cache.get(token_hash_value)
    if cached is not None:
        # Phase 4: bind the ContextVar on the hot path too so the
        # downstream DB session sees the correct user_id.
        set_current_user_id(cached.user_id)
        return cached

    # Cold path: validate JWT against Keycloak JWKS
    try:
        keys = await _get_jwks_keys(
            settings.keycloak_jwks_url, kid=_unverified_kid(raw_token)
        )
        payload = _decode_jwt_with_allowed_issuers(
            raw_token,
            keys,
            audience=settings.jwt_audience,
            primary_issuer=settings.keycloak_issuer,
            extra_issuers=settings.keycloak_issuer_extras,
        )
    except JWTError as exc:
        logger.warning("JWT validation failed: %s", exc)
        raise HTTPException(status_code=401, detail="Invalid or expired token") from exc

    sub = payload.get("sub")
    if not sub:
        raise HTTPException(status_code=401, detail="Token missing subject claim")

    agent = _detect_agent_from_user_agent(request.headers.get("user-agent") or "")

    # Scopes from JWT scope claim — space-separated per OAuth2 standard
    scope_str = payload.get("scope", "")
    scopes: tuple[str, ...] = tuple(sorted(scope_str.split())) if scope_str else ()

    user_ctx = UserContext(
        user_id=sub,
        username=payload.get("preferred_username") or sub,
        agent_type=agent,
        scopes=scopes,
        token_id=payload.get("jti"),
        is_admin=is_admin_scope(scopes),
        extra={
            "email": payload.get("email", ""),
            "name": payload.get("name", ""),
        },
    )

    # Cache the result. TTL is bounded by min(jwt.exp - now, default_ttl)
    # so the cache never holds an entry beyond the JWT's own validity.
    jwt_exp = payload.get("exp")
    cache_ttl: int | None = None
    if jwt_exp is not None:
        remaining = int(jwt_exp - time.time())
        if remaining > 0:
            cache_ttl = min(remaining, settings.token_cache_ttl_seconds)
    cache.put(token_hash_value, user_ctx, ttl_seconds=cache_ttl)

    # Phase 4: bind the ContextVar so the SQLAlchemy after_begin listener
    # sees the Keycloak sub on the next DB query. Postgres RLS policies
    # then gate cross-user reads at the infrastructure layer.
    set_current_user_id(user_ctx.user_id)

    return user_ctx
