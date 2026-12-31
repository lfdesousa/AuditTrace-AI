# audittrace-librechat-bff

The M3 LibreChat console's Backend-for-Frontend sidecar (ADR-042 §5
Option A — dedicated sidecar, as opposed to Option B, hosting BFF
endpoints inside `audittrace-server` itself). Specs:
`specs/2026-08-24-SPEC-m3-librechat-console.md` (WU-2 scope, the chat
path) and `specs/2026-08-30-SPEC-m3-souvenirs-sovereign-memory.md`
(WU-D2-1, the memory-proxy path below).

## What it does

Two proxy surfaces, both fail-closed through the SAME exchange choke —
one confidential client, one audit boundary, for both chat and memory:

**Chat — `POST /v1/chat/completions`:**

1. Receives the per-user token LibreChat forwards (`Authorization: Bearer`).
2. Validates it against the AuditTrace Keycloak realm's JWKS (signature,
   issuer, expiry — deliberately NOT audience; see `bff/auth.py`).
3. RFC 8693 token-exchanges it via the confidential client
   `audittrace-librechat-bff` for a fresh access token minted for the
   SAME subject, requesting the `audittrace-librechat` client's
   audience so the result carries `aud=audittrace-server` +
   `audittrace:query` (that client's own `aud-audittrace-server`
   protocol mapper + default scope grant, shipped in WU-1).
4. Proxies to the orchestrator with the minted token, streaming the
   response back byte-identical.

**Model list — `GET /v1/models`:** the same token validation, scope
pre-check and exchange as the chat path, then the memory server's answer
relayed byte for byte (the caller's query string is not forwarded). A
refusal is logged, never recorded as a refused turn.

**Memory (Souvenirs panel) — `GET/POST/PUT/DELETE /memory/{path}`
(M3-WU-D2-1):**

1. Same token extraction + JWKS validation as the chat path (step 1-2
   above).
2. RFC 8693 token-exchanges the SAME way, but requests the memory scope
   set explicitly (`bff/memory_scopes.py::MEMORY_SCOPE_STRING` — the
   four per-user-layer reads + the three writable-layer writes; NEVER
   `audittrace:admin`) via the exchange's `scope=` parameter
   (`bff/exchange.py::exchange_token`'s `requested_scope`). These
   scopes are OPTIONAL (not default) on `audittrace-librechat`, so only
   an exchange that asks for them by name gets them — the browser's own
   login token never carries write access to the store.
3. Proxies to the orchestrator's `/memory` API (`bff/memory_proxy.py`),
   byte-faithfully and fail-closed: a 401/403/404 the orchestrator
   returns is relayed as-is, never translated or retried with a
   different credential. Isolation (RLS, per-user manifest scoping,
   ADR-062) is entirely the memory API's job — this proxy adds no
   cross-user query, `$or`, or global escape.

## Why a separate top-level component, not `src/audittrace/`

- **It is a distinct deployable.** Per the spec: "a separate deployable
  sidecar with its own image" — not a code path inside the orchestrator
  process. `src/audittrace/` is `audittrace-server`'s package; folding
  the BFF in there would make one Python package serve two different
  runtime roles behind two different `Settings` classes, which is
  exactly the module-boundary smell PYTHON-ENGINEERING §11 flags.
- **The `/v1` schema stays untouched.** The BFF never imports from
  `src/audittrace` — it calls `/v1/chat/completions` over HTTP like any
  other client. This makes "the BFF cannot mutate the frozen `/v1`
  request/response shape" a structural property, not a discipline to
  remember.
- **Independent lifecycle.** A different image, a different `Settings`
  env prefix (`AUDITTRACE_BFF_*` vs `AUDITTRACE_*`), a different port
  (8766 vs 8765) — it ships, scales, and restarts independently of
  `audittrace-server`, matching the "sidecar" framing in the spec and
  ADR-042 §5.
- **Consistent with repo convention.** `webui/` is already a top-level,
  independently-servable component (a static SPA + `serve.py`) that
  talks to `/v1` the same way. `bff/` follows the same shape: a
  top-level directory, its own `Dockerfile`, its own tests
  (`tests/bff/`), wired into `make test`'s coverage gate the same way
  `scripts/deploy` is (see the `Makefile` `--cov=bff` flag).

## What this WU deliberately does NOT do

Per the spec's scope fence — WU-3's job, not WU-2's:

- No `docker-compose.edge.yml` `console` profile / `librechat.yaml`.
- No MongoDB service, no LibreChat itself.
- No Helm chart Deployment/Service for the BFF image (WU-2 ships the
  code + image recipe; wiring it into the chart/compose topology is a
  deployment concern for the WU that also stands up the `console`
  profile).

## Configuration (env-parameterized, laptop defaults)

All settings live in `bff/config.py` under the `AUDITTRACE_BFF_*` env
prefix. The one setting with NO default — `AUDITTRACE_BFF_EXCHANGE_CLIENT_SECRET`
— is the confidential client's secret; it MUST be Vault/env-sourced at
deploy time, never hard-coded. The BFF process refuses to start
(`Settings()` raises during lifespan startup) if it is unset.

## The `audittrace-librechat-bff` Keycloak client

A confidential client added to both `keycloak/realm-audittrace.json`
and `charts/audittrace/files/realm-audittrace.json` (WU-2 scope, per
the spec's "if required, add it to both realm files + its drift-guard
entry"). `clientAuthenticatorType: client-secret`,
`serviceAccountsEnabled: true`, no literal secret value committed
(Keycloak generates one on import — same pattern as `audittrace-dev`;
see `scripts/mint-dev-jwt.sh`'s header comment for the retrieval
runbook). It carries no `defaultClientScopes` of its own: its only job
is to authenticate the token-exchange call; the resulting token's
audience/scope come from the `audience=` exchange parameter and the
target client's own scope profile, not from this client's scope grants.
The chat turn's target is the dedicated `audittrace-librechat-chat`
client (LC10A-CHAT-EXCHANGE-SCOPE; `AUDITTRACE_BFF_CHAT_EXCHANGE_AUDIENCE`),
whose DEFAULT scopes are exactly `bff/chat_scopes.py::CHAT_SCOPES`; the
BFF requests those six by name and refuses (502 `token_exchange_invalid`) any minted token with a
scope outside `CHAT_SCOPE_CEILING`, and answers a caller whose own token
lacks one of them with an explicit 403 `insufficient_scope` before any
exchange. Keycloak 24's legacy exchange grants the target's DEFAULT scopes
plus requested optionals the subject holds, and, when `scope` is omitted,
the subject token's own scopes (not "the target's defaults").

The console's audit-evidence proxy (`GET /console/evidence/messages/{id}` and
`/console/evidence/interactions/{id}`; CONSOLE-AUDIT-EVIDENCE) copies that
pattern layer for layer: the dedicated `audittrace-librechat-evidence` client
(`AUDITTRACE_BFF_EVIDENCE_EXCHANGE_AUDIENCE`, chart value
`console.bff.evidenceExchangeAudience`) whose only DEFAULT scope is
`bff/console_evidence_scopes.py::EVIDENCE_SCOPES` (`audittrace:audit`), a 403
pre-check before any exchange, and `EVIDENCE_SCOPE_CEILING` (a mint outside it is
a 502 before the `granted=` log line). Roll the memory server out before the BFF.

**Deviation note (documented per the builder's fail-closed-choice
discipline, CONFIRMED by live evidence 2026-08-29):** wiring the
Keycloak-server-side "legacy token exchange" admin fine-grained
permission grant (the policy that authorizes `audittrace-librechat-bff`
to exchange tokens targeting `audittrace-librechat`) is an
operator-provisioning step analogous to `scripts/setup-memory-scopes.sh`'s
post-import `kcadm` binding — it is NOT expressible as static
realm-import JSON on Keycloak 24.0 (the version pinned in
`docker-compose.yml`), and stands up a real Keycloak admin session this
WU's sandboxed build environment cannot reach (no cluster credentials).

Live-evidence run against the REAL deployed front door
(`https://audittrace.local`, v1.24.10) confirmed the gap is even one
layer deeper than the permission grant: a real RFC 8693 exchange
request against the LIVE Keycloak token endpoint (using a real,
currently-valid operator token as `subject_token`) returned
`HTTP 400 {"error":"unsupported_grant_type","error_description":
"Unsupported grant_type"}` — the live Keycloak realm does not yet have
the `token-exchange` feature flag enabled at the server level at all
(Keycloak's `--features=token-exchange` startup flag; a chart/Helm
values change, not a realm-JSON change). `bff.exchange.exchange_token`
correctly raised `TokenExchangeError` and the BFF never proceeded to
proxy — proving the fail-closed path is real against live infra, not
just mocks. The concrete deploy-time follow-up before WU-3 exercises
the BFF against a live Keycloak is therefore two-part: (1) enable the
`token-exchange` feature flag on the Keycloak workload, THEN (2) grant
the admin fine-grained exchange permission described above.

## Chat-route errors (BFF-CHAT-ROUTE-ERRORS)

Every answer the BFF itself gives on `POST /v1/chat/completions` is an OpenAI
error object (`{"error": {"message", "type", "param", "code", "status"}}`) with
a fixed message that names a cause class; nothing from a token, a request
header or a Keycloak response is interpolated (`bff/chat_refusals.py`).

| `error.code` | Status | Cause |
|---|---|---|
| `missing_token` | 401 `WWW-Authenticate: Bearer` | no bearer credentials |
| `invalid_token` | 401 `WWW-Authenticate: Bearer error="invalid_token", ...` | invalid or expired token; also Keycloak refusing the subject token (400 + `invalid_token`) |
| `auth_service_unavailable` | 502 | JWKS or token endpoint unreachable, 5xx, or an answer that cannot be used |
| `token_exchange_refused` | 502 | any other 4xx of the token endpoint (server configuration) |
| `token_exchange_invalid` | 502 | 200 with an unusable token |
| `upstream_unavailable` | 502 | the memory server cannot be reached |
| `internal_error` | 500 | the last resort (`bff/chat_last_resort.py`): an exception nobody foresaw |

Each refused turn logs one `chat.refused` event (code, status, verified `sub`,
`session_id`, the caller's `inbound_trace_id`, `route`, cause). The memory server's own
answers are relayed untouched. The chart bounds the fork's retries for this
endpoint with `console.librechat.endpointMaxRetries` (default 1).

## Image route (IMAGES-AUDITED)

`POST /v1/images/generations` is the chat route's twin: the same inbound validation, the
same caller pre-check, and the same token exchange (all six `CHAT_SCOPES`, from the chat
audience, bounded by the chat ceiling), then the body is proxied byte-identical to the
memory server's audited `/v1/images/generations`. A sign-in that holds only
`audittrace:query` cannot generate images through the console.

The refusals are the chat catalogue's: same codes, statuses, types and challenges. Only the
sentence changes (`bff/images_refusals.py`: "This sign-in cannot generate images", "Image
generation is temporarily unavailable"), and a refused call is recorded at the memory server
as `route: "images"`. Roll the memory server out BEFORE the BFF: an older server answers 422
to that record (the refusal row is lost, one WARNING, the answer is unchanged).

## Web search route (B6 WEB-SEARCH-AUDITED)

`POST /v1/web/search` is the image route's twin with its own scope: the same inbound
validation, then a caller pre-check for `audittrace:web_search` ALONE (a sign-in without it
is refused 403 before any exchange, naming web search and never chat), then an exchange for
exactly that scope from its own audience (`AUDITTRACE_BFF_WEB_SEARCH_EXCHANGE_AUDIENCE`,
default `audittrace-librechat-search`, a realm client whose only default scope is
`audittrace:web_search`), then the body is proxied byte-identical to the memory server's
`/v1/web/search` with the console ids (`X-Session-Id`, `X-AuditTrace-Message-Id`).

The refusals are the chat catalogue's (`bff/web_search_refusals.py` words them), and a
refused call is recorded at the memory server as `route: "web_search"`. Roll the memory
server out BEFORE the BFF, as for the image route.
