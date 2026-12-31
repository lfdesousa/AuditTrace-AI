# Bruno collection — AuditTrace-AI

Public-API smoke + walkthrough collection. Mirrors every route in `docs/reference/audittrace/openapi.yaml` so a Bruno run against a deployed image is the live-evidence pivot — no curl-by-hand.

## Layout

```
bruno/audittrace/
├── audit/          — /interactions, /sessions
├── auth/           — Device Flow init/poll/refresh (RFC 8628, ADR-032)
├── chat/           — /v1/models, /v1/chat/completions
├── context/        — /context (memory bundle for a query)
├── environments/   — cluster + local
├── health/         — /health, /metrics, /openapi.json
├── images-ingest/  - POST/GET /memory/images (IR-1)
├── mcp/            — POST /mcp (JSON-RPC, ADR-063 Phase 1+2 A/B/C)
├── memory/         — per-layer CRUD + index/upload (5 ops × 4 layers)
│   ├── conversational/
│   ├── episodic/
│   ├── procedural/
│   └── semantic/
├── session/        — /session/save, /session/summary
└── system/         - /system/trust-store (ADR-052), /system/image-ingest/policy (IR-1)
```

## Getting started

1. Install Bruno (CLI or desktop): https://www.usebruno.com/.
2. Open this collection in Bruno.
3. Pick an environment:
   - **`local`** — `http://localhost:8765`, Keycloak on `localhost:8081`. Used with the docker-compose dev stack.
   - **`cluster`** — `https://audittrace.allaboutdata.eu:30952`. Used against the k3s deploy.
4. Mint an access token via the Device Flow chain (`auth/01-device-flow-init` → open the URL in a browser → `auth/02-device-flow-poll`). The polled response writes `accessToken` into the env's secret vars.
5. Run any request. The bearer auth on each .bru pulls `{{accessToken}}` from the env automatically.

## Scopes per request

The default env scope string includes every routine + admin scope:

```
openid memory:episodic:read memory:procedural:read memory:semantic:read
memory:conversational:read-own memory:episodic:write memory:procedural:write
memory:semantic:write audittrace:query audittrace:context audittrace:audit
audittrace:admin
```

`audittrace:admin` was added 2026-05-09 alongside the new
`/system/trust-store/*` admin endpoints (ADR-052 §5). If you don't
need admin paths, you can trim the scope to keep token surface
minimal.

## What's covered (post-2026-05-09 update)

| Route | Coverage |
|---|---|
| `GET /health` | health/health.bru |
| `GET /metrics` | health/metrics.bru |
| `GET /openapi.json` | health/openapi.bru (unauthenticated, like `/health`) |
| `POST /v1/chat/completions` | chat/02-chat-completions.bru, chat/03-chat-completions-param.bru, chat/04-chat-untrusted-traceparent.bru |
| `GET /v1/models` | chat/01-list-models.bru |
| `POST /context` | context/01-context.bru ← **NEW 2026-05-09** |
| `GET /interactions` | audit/01-list-interactions.bru |
| `POST /interactions` | audit/03-create-interaction.bru ← **NEW 2026-05-09** |
| `GET /sessions` | audit/02-list-sessions.bru |
| `POST /session/save` | session/01-save-session.bru ← **NEW 2026-05-09** |
| `POST /session/summary` | session/02-summary-session.bru ← **NEW 2026-05-09** |
| `POST /memory/upload` | memory/upload-legacy.bru |
| `POST /memory/index` | memory/index-single-file.bru, memory/index-legacy.bru |
| `GET/POST/DELETE/PUT /memory/{layer}/{...}` | memory/{conversational,episodic,procedural,semantic}/01..05 |
| `GET /system/trust-store` | system/01-trust-store-get.bru ← **NEW 2026-05-09** |
| `POST /system/trust-store/refresh` | system/02-trust-store-refresh.bru ← **NEW 2026-05-09** |
| `GET /system/models/catalogue` | system/04-model-catalogue-get.bru |
| `PUT /system/models/catalogue` | system/05 (change, `catalogueDocument`), system/06 (invalid, 400), system/07 (without admin, 403) |
| `POST /mcp` (JSON-RPC) | mcp/01-tools-list.bru, mcp/02-tools-call-read.bru, mcp/03-tools-call-write.bru, mcp/04-tools-call-broker-template.bru, mcp/05-no-auth-401.bru ← **NEW 2026-08-24 (ADR-063 Phase 2 Track C, folds read+write+broker+negative)** |

## Chat recall + TRACEPARENT-TRUST chain (BRUNO-CHAT-PARAM)

Closes the v1.30.0 candidate verify gaps F2 (no parameterisable chat
request that can drive a recall turn), F3 (corroboration tests passing
vacuously as separate runs) and F5 (no shipped request sends a
`traceparent`).

| Request | Proves |
|---|---|
| `chat/03-chat-completions-param.bru` | `POST /v1/chat/completions` with the prompt from env `chatPrompt` (default asks for the ratified memory-mode decision, which triggers a recall in `memory_mode=tools`), optional `X-Session-Id` from `chatSessionId`, `stream:false`. 200 + OpenAI shape (id/object/created/model/choices/usage), additive-only key check, and with `expectSourcesTrailer=true` the LC-6 trailer `\n\n**Sources consultées**\n- <source_ref>...` at the END of `choices[0].message.content` (label: `routes/_sources_trailer.py:47`; appended by `routes/chat.py:1890-1896` when `AUDITTRACE_RESPONSE_SOURCES=trailer`). |
| `chat/04-chat-untrusted-traceparent.bru` | Same call with a valid W3C `traceparent` (env `inboundTraceparent`, default carries the obviously synthetic trace id `0123456789abcdef0123456789abcdef`) and a unique `X-Session-Id`. |
| `chat/05-audit-session-server-trace.bru` | Finds the 04 interaction by session: exactly one row, 32-hex non-zero `trace_id` that is NOT the inbound id. Stashes the server trace id + interaction id. |
| `chat/06-tempo-inbound-link-on-server-trace.bru` | Proves the header ARRIVED: reads the server trace from Tempo (`tempoUrl`, cluster default `http://localhost:3200`; bounded poll, 12 x 5 s, for ingest delay) and asserts `audittrace.inbound.trace_id` == the inbound id and a span link to it exists. Without this the chain could not tell "not adopted" from "never received" (header dropped by 04 or stripped by the gateway). Only the inbound attributes/links are extracted; the response body is replaced so the Langfuse key literal in span attributes never reaches a capture. |
| `chat/07-audit-inbound-trace-zero-rows.bru` | `GET /interactions?trace_id=<inbound>` returns **0 rows**: the server never adopted the caller's trace context (`telemetry.py:90` `ServerMintedTraceContext`, `:145` `inbound_trace_context_hook`). Fails if the server adopted it. |
| `chat/08-audit-server-trace-one-row.bru` | Positive control: the same filter with the server id returns exactly the 04 interaction, so the 0 in 07 is not a broken filter. |
| `chat/09-audit-tool-calls-of-traceparent-turn.bru` | The `tool_calls` audit rows (ids, tools, scopes) of that interaction; with `expectSourcesTrailer=true` at least one recall tool (`recall_*` / `read_decision`) is required. |
| `chat/16-chat-image-part-non-stream.bru` | `POST /v1/chat/completions` with an `image_url` content part (default: a small test diagram, env `imagePartData`); 200, OpenAI shape, the answer names what the image shows, `x-trace-id` stashed. |
| `chat/17-chat-image-part-no-projector.bru` | The same image part with a model routed to a server without a vision projector (env `imageNoProjectorModel`, default `mistral`): HTTP 400, `code=image_input_unsupported`, the whole error object compared; `x-trace-id` stashed. Needs that route's server up. |
| `chat/22-chat-unknown-part-non-stream.bru` | `POST /v1/chat/completions` with a text part and a part of an unknown type (`custom_blob`, env `unknownPartCanary`, a fixed short base64 canary). The status is recorded, not asserted; the body must not echo the canary; `x-trace-id` stashed as `unknownPartTraceId` for `audit/02-list-by-trace-id.bru`, Tempo and Langfuse, where the canary must be absent. |
| `chat/23-chat-stream-client-disconnect.bru` | `POST /v1/chat/completions` streamed, long answer (env `disconnectPrompt`). A pre-request script opens the stream, reads until the first frame carrying content, destroys the connection and skips the request's own HTTP step (#492); the cut is after content, never before (Bruno's request `timeout` is an idle timeout and cannot do this). Needs `bru run ... --sandbox=developer`; fails loudly otherwise or if no content arrives within `disconnectFirstContentMs`. The session id (`disconnectSessionId`, generated per run) is stashed for `chat/24`. |
| `chat/24-audit-client-disconnect-row.bru` | `GET /interactions?session_id=` for the `chat/23` turn: exactly one row, `status` `failed`, `failure_class` `client_disconnected`, `trace_id` present; stashes `disconnectInteractionId` and `disconnectTraceId`. |
| `chat/25-chat-stream-client-tool-call.bru` | F32 API-level proof, part 1. `POST /v1/chat/completions` with `stream:true`, the fork's `audittrace_image` tool (env `chatModel`, default `audittrace-default`; `toolCallPrompt`, `toolCallSessionId`). Asserts at least one `delta.tool_calls` item, `role: assistant` on every frame that carries one, an integer `index` on EVERY item, and that merging by index gives name `audittrace_image` and JSON arguments with a non-empty `prompt`; stashes them as `toolCallArguments`. |
| `chat/26-chat-measure-non-stream.bru` | APERTUS measurement (M1, M10): one plain non-stream turn. Env `chatModel`, `chatPrompt`, `chatThinking` (empty = no `X-Thinking` header), `chatSessionId`; visible answer, tokens above 0, `x-trace-id` stashed. |
| `chat/27-chat-measure-stream.bru` | The same, streamed (M2, M3, M4). `chatStreamUsage=true` adds `stream_options.include_usage`. |
| `chat/28-chat-measure-oversized-max-tokens.bru` | M6: `max_tokens` = `oversizedMaxTokens`; expects a relayed 4xx whose message states a limit. A provider that caps silently answers 200 and the request is red. |
| `chat/29-chat-measure-french-tasks.bru` | M9: five fixed French tasks chosen by `frenchTask` (1 to 5), invented material; scored by hand. |
| `chat/30-chat-measure-web-search-tool.bru` | M8a, M12: streamed turn offering the console's `audittrace_web_search` definition; prompt from `webSearchPrompt`; forwarded tool names stashed. |
| `chat/31-chat-measure-long-prompt.bru` | M7: the script builds a long prompt from `longPromptRepeats` with a marker as the last sentence; the answer names it and `prompt_tokens` reaches `longPromptMinTokens`. |
| `chat/32-chat-model-not-offered.bru` | I3, catalogue on: a model that is not offered is 404 `model_not_found`, no upstream call. Every other chat request takes env `chatModel`. |
| `images/01-generations-from-tool-call.bru` | F32 part 2, run in the SAME `bru run` after chat/25. `POST /v1/images/generations` with the stashed arguments (fallback env `imagesFallbackPrompt`). Env `imagesExpect`: `upstream-down` (default) asserts the exact 502 `images_upstream_error` error object, `ok` asserts 200 with a non-empty `data[0].b64_json`; `x-trace-id` stashed as `imagesTraceId`. |
| `search/01..07` | B6 WU-L, the audited web search through the public API (`bru run search --env cluster`). `01` `POST /v1/web/search` (200, contract, row id stashed as `searchInteractionId`; needs `audittrace:web_search`, login with `AUDITTRACE_EXTRA_SCOPES="audittrace:web_search"`); `02` the restricted token slot `tokenUserA` gets exactly 403; `03` `PUT /system/web-search/read-policy` (admin, document from env `searchPolicyHosts`, default the listed set `en.wikipedia.org,fr.wikipedia.org` answering outcome `listed`; `--env-var searchPolicyHosts=*` is the explicit whole-web opt-in and answers `all`) 200; `04` an invalid document is exactly 400 `web_search_policy_invalid`; `05` `GET /evidence/interactions/{id}` of the search row, `integrity.recomputed` `match`; `06` the same PUT with an engine selection from env `searchPolicyEngines` (default `duckduckgo`, inside the chart ceiling) 200, which narrows the live selection (run `03` again afterwards: it restores every engine of the ceiling); `07` a selection naming `audittrace-no-such-engine` is exactly 400 `web_search_engine_not_supported`, `param` `engines`. Inputs `searchQuery`, `searchMaxResults`, `searchFetchPages`, `searchPolicyHosts`, `searchPolicyEngines`, `searchInteractionId` (env defaults). Pinned by `tests/test_bruno_search_folder.py`. |

**These must run in ONE `bru run`.** 05-09 read runtime vars (`bru.setVar`)
set by 04/05 and each carries a precondition test that FAILS (it does not pass vacuously)
when the earlier requests did not run in the same invocation. Run
sequence is the `seq` order:

```bash
cd bruno/audittrace
bru run chat --env cluster --env-var expectSourcesTrailer=true \
  --output /tmp/chat-param-run.json     # folder form: 01..09
# or only the new chain (explicit paths, one invocation):
bru run chat/03-chat-completions-param.bru chat/04-chat-untrusted-traceparent.bru \
  chat/05-audit-session-server-trace.bru chat/06-tempo-inbound-link-on-server-trace.bru \
  chat/07-audit-inbound-trace-zero-rows.bru chat/08-audit-server-trace-one-row.bru \
  chat/09-audit-tool-calls-of-traceparent-turn.bru \
  --env cluster --env-var expectSourcesTrailer=true --output /tmp/chat-param-run.json
```

Knobs: `chatPrompt`, `chatSessionId` (empty = generated), `expectSourcesTrailer`
(`true` only against a deploy with `AUDITTRACE_RESPONSE_SOURCES=trailer`),
`inboundTraceparent`, `tempoUrl`. A recall turn on the local model can take minutes.
`--output` JSON masks the bearer token; secret-scan it before sharing.

## Live-validation — 2026-05-09

All 4 newly-added requests smoke-tested via curl against the v1.0.16 cluster:

- `POST /context` — returns `{context_string, layer_stats, query, project, retrieved_at}`.
- `POST /session/save` — accepts `{project, interactions[]}`, returns `{status: "ok", project, interactions_saved, metadata}`.
- `POST /session/summary` — accepts `{project, summary, key_points[], session_id}`, returns `{status: "ok", session_id, project}`.
- `GET /system/trust-store` — returns 200 with `{sha256, builder_id, cert_count, source_url, built_at}` when the bundle is provisioned, 404 otherwise.
- `POST /system/trust-store/refresh` — returns 200 with the new bundle's metadata after walking EU LOTL + Swiss TSL (~25-35 s).
- `POST /interactions` — returns 200 with the persisted record's id.

## Pre-M5 demo walkthrough

For the M5 off-LAN rehearsal (HARD 2026-05-15) the recommended Bruno run order:

1. `health/health.bru` — confirm version + components.
2. `auth/01-device-flow-init.bru` → `auth/02-device-flow-poll.bru` — mint a token (interactive, opens browser).
3. `system/02-trust-store-refresh.bru` — provision the trust store (one-time per fresh install).
4. `system/01-trust-store-get.bru` — verify metadata.
5. `memory/upload-legacy.bru` — upload a fixture PDF.
6. `memory/index-single-file.bru` — index it.
7. `memory/episodic/01-list.bru` — confirm signature_status flipped correctly.
8. `chat/02-chat-completions.bru` — exercise the augmented chat path.
9. `audit/01-list-interactions.bru` — show the audit row appeared.

## Image ingest (IR-1)

Corpus tier, run with the operator's `accessToken`. The corpus image scopes are optional scopes of
`audittrace-opencode` that Keycloak grants only to a holder of the realm role `corpus-curator`;
give yourself the role once, then log in asking for them:

    AUDITTRACE_EXTRA_SCOPES="memory:corpus:images:read memory:corpus:images:write memory:episodic:write audittrace:admin" scripts/audittrace-login
    scripts/audittrace-login --env-key tokenUserA     # a user WITHOUT corpus-curator and audittrace-admin

The input files are generated, never committed: the commands are in the docs of
`images-ingest/01-precondition-disabled-503.bru`. Run in this order, with `--env cluster`:

| # | Request | Expect |
|---|---|---|
| 1 | `images-ingest/01-precondition-disabled-503` | 503 `image_ingest_disabled` (before the policy) |
| 2 | `system/05-image-ingest-policy-put-enable`, then `system/04-image-ingest-policy-get` | 200, 200 |
| 3 | `images-ingest/02-corpus-upload-one-202` and `03-status-until-stored` in ONE `bru run` | 202, then stored |
| 4 | `images-ingest/04-corpus-bulk-mixed-202` | one accepted, `image_svg_not_supported`, `image_too_large` |
| 5 | `images-ingest/05-eicar-refused-at-intake-422` | 422 `image_format_not_supported` |
| 6 | `images-ingest/06-corpus-upload-without-write-scope-403` | 403 naming `memory:corpus:images:write` |
| 7 | `images-ingest/08-pdf-route-image-400` | 400 naming `/memory/images` |
| 8 | `system/06-image-ingest-policy-put-corpus-cap`, `images-ingest/07-cap-reached-limit-reached` | 200, `image_limit_reached` |
| 9 | `system/07-image-ingest-policy-put-restore` | 200, caps back to 100 |

The private tier has no request here (it needs a console client token) and is covered by the unit
tests. `rejected_malware` cannot be produced through the public API with EICAR: see the docs of
`05`. The refusal requests `images-ingest/20`, `20a`, `21`, `21a` and `23` are run by name (see the
docs of `20`); a run of the whole folder also runs `01` to `08`, which depend on the order above.

Two body refusals have no request here and are proven by the unit tests only: 400 (broken multipart
framing), because Bruno CLI rebuilds any body sent with a multipart content type into its own valid
form, so the server never sees the broken framing (it answers 422); and 408 (slow body), which Bruno
cannot send.

## Multiple identities and paging

`identities/` holds the requests for a run with two realm users (A and B, base
memory write scopes) plus the operator as curator and audit reader. Mirror each
user's token into its own variable (the operator keeps the default pair):

    AUDITTRACE_TOKENS_DIR=<dir-of-user-a> scripts/audittrace-login --sync-env --env-key tokenUserA
    AUDITTRACE_TOKENS_DIR=<dir-of-user-b> scripts/audittrace-login --sync-env --env-key tokenUserB
    scripts/audittrace-login --env-key tokenUserA --unset-env     # remove the line afterwards

`--env-key VAR` writes VAR only; `accessToken` / `AUDITTRACE_TOKEN` are left as
they were. List requests take `listLimit` (default 100, max 500) and
`listOffset` (default 0). `mcp/02-tools-call-read.bru` sends `X-Session-Id` (a fresh value per run, or
`--env-var mcpSessionId=...`).
