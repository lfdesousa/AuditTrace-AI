# AuditTrace WebUI — minimalist OIDC + chat probe + memory backoffice

A single-page browser harness that exercises the full
**OIDC Authorization Code + PKCE** flow against the `audittrace-webui`
Keycloak client, then uses the resulting JWT to:

1. Hit `/v1/chat/completions` (the **Chat** tab — original purpose).
2. Administer the three non-conversational memory layers via the
   v1.0.3 CRUD endpoints (the **Memory** tab — added v1.0.5).

This is a **harness**, not a product. It exists to:

1. Provide a real browser-side flow (rather than a CLI helper) for
   live-evidence screenshots that demonstrate ADR-042 (BFF-first OIDC)
   and ADR-044 (External IdP federation via Keycloak brokering).
2. Give a concrete example of the protocol any future first-party UI
   (LibreChat, audit dashboards) can lift verbatim. Vanilla JS, no
   build step.
3. Let an operator validate that the realm wiring is correct without
   spinning up LibreChat.
4. Let an operator administer ADRs / SKILLs / semantic docs from a
   browser instead of `kubectl exec`-ing a pod and running
   `seed-memory.py`. Per-layer write scopes gate every action and
   buttons gray out when the JWT is missing the right scope.

The full first-party UI work lives separately under M3 (LibreChat
Day-1, see `project_m3_librechat_split` memory). This webui is
deliberately *minimal* — it is not LibreChat in disguise.

## Quick start

```bash
# 1. Make sure k3s is up and Keycloak's `audittrace-webui` client exists
#    (see Phase 1 of the M2 runbook).

# 2. Serve the webui at http://localhost:8765/
./webui/serve.py
#    or, equivalently:  python3 -m http.server -d webui --bind 127.0.0.1 8765

# 3. Open http://localhost:8765/ in a browser.
# 4. Click "Sign in" → Keycloak → (optional) federated IdP → JWT.
# 5. Click "Send /v1/chat/completions".
```

## What the page does

- **PKCE generation** in `crypto.subtle` — random verifier, SHA-256
  challenge, stored in `localStorage` across the redirect.
- **Authorization Code flow** with optional `kc_idp_hint` parameter
  to pre-select a brokered IdP (e.g. `google-test`).
- **Token exchange** against `/realms/audittrace/protocol/openid-connect/token`.
- **JWT decoding** — header.payload split + base64url decode of the
  payload, displayed inline.
- **Chat probe** (Chat tab) — `POST /v1/chat/completions` with the
  JWT as bearer; response shown inline.
- **Memory backoffice** (Memory tab) — full CRUD on episodic /
  procedural / semantic layers via the v1.0.3 endpoints. Per-layer
  layer-pill switcher; manifest table with key, title,
  `modified_at_ms` (rendered UTC), `modified_by_user_id`, soft-delete
  state; New / Edit / Delete (soft) actions on each row. Buttons
  disable when the JWT lacks `memory:<layer>:write` so the operator
  sees the scope gate before clicking.
- **Semantic tab counter and defaults.** The Collection field starts empty, so the list
  shows every collection you may read; type a name to filter, and the New form opens on that
  name (or on `decisions` when the field is blank). The counter reads `<page length> of
  <total> item(s)` from the same list response; it reads `<page length> item(s)` when the
  response carries no total. The list is one request with no paging.
- On the Semantic tab the total in the counter ("100 of 340 item(s)") is a floor, not an exact count, when ChromaDB holds more rows without a manifest entry than the server's discovery read returns.
- **Tier switch and tier chips** (Memory tab). A tier chip (`corpus`, `private`) marks each
  list row that reports a tier. On the Semantic layer a New document can be saved straight to
  the shared corpus with the switch in the form; it is disabled, with the reason written
  beside it, on the file layers, on an edit (an edit keeps the stored tier) and when the
  token carries no `memory:corpus:<collection>:write` scope.
- **Upload, index, publish** (Memory tab). A PDF is quarantined and scanned (HTTP 202); a
  markdown note is stored at once in your private tier. Each stored document has
  **Index (private)** and **Publish to shared corpus** buttons, which call
  `POST /memory/index?file=<key>` with and without `&promote=corpus`. The result chip shows
  the server's `status`, the `tier` it wrote and the chunk count, or the server's refusal
  text (a 403 names the missing scope). A PDF is publishable only at `scanned_clean`; until
  then the buttons are disabled and read "scan pending". A publish whose answer does not
  say `tier corpus` is shown as a failure.
- **Hosted mode.** Served from any host other than `localhost`, `127.0.0.1` or `[::1]` (the
  page behind the front door at `/curator/`), the page fills the issuer
  (`<origin>/realms/audittrace`), the API base (`<origin>`) and the redirect URI
  (`<origin>/curator/`) from its own origin, uses the client `audittrace-curator`, asks only
  for the scopes that client holds (no chat scope), never renders the raw token and hides
  the Chat tab when the token has no `audittrace:query`. Every server- or user-supplied
  string is escaped before it reaches the page; a caught error shows the server's `detail`
  and goes to the browser console, and nothing diagnostic is written to storage.
- **Signature audit chips** (Memory tab → episodic / procedural /
  semantic) — each row carries a coloured `signature_status` chip
  per the 10-class taxonomy (ADR-052 §1 + ADR-054 §1 + #460). At a glance:
  green `signed_valid`, red `signed_invalid` / `signed_tampered`,
  amber `signed_expired`, neutral `signed_untrusted`, italic for
  the operator/runtime classes (`check_skipped`, `check_unavailable`,
  `check_failed`, `check_error`). Empty cells mean `signature_status` was null
  (pre-tier-A row, or non-PDF). Added 2026-05-09 for M5 demo
  readiness — the audit signal needs to be visible in the UI, not
  just in `psql` queries.

## Removing a wrongly published document

There is no remove button and no new route. A curator who published the wrong document asks
an operator, who uses existing public routes with a properly scoped token:

1. **Find the publish.** Read the audit rows of the publish (a token with `audittrace:audit`;
   the Bruno `audit/` requests). The row carries the curator's `sub`, `tier=corpus`, the key
   and the collection; a refused publish is there too, with `outcome=failed`.
2. **Remove it.** `DELETE /memory/semantic/{collection}/{document_id}` (Bruno
   `memory/semantic/05-delete.bru`) with `memory:semantic:write` and the corpus write scope
   of that collection. A soft delete tombstones the whole document; `?hard=true` needs
   `audittrace:admin`.
3. **Confirm by recall.** Ask the chat, or the recall request of the Bruno collection, for a
   sentence unique to the document: it must no longer be cited.
4. **Nothing else moves.** The curator's private source object is untouched and still reads.

This route removing a published document is read from the code, not yet exercised live; the
live leg that proves it is L13 of the spec.

## Trust model + scope

- **Two ways to run it.** Locally, `serve.py` binds 127.0.0.1, never
  `0.0.0.0`; the page is for the operator running the live-evidence
  test, not for LAN users. Hosted (any other origin: the page served
  behind the front door at `/curator/`), the page is same-origin with
  Keycloak and the API, uses the `audittrace-curator` client, and never
  renders the raw access token (the Access token textarea is hidden and
  not filled; the decoded claims stay visible). Nothing else about the
  trust model differs between the two.
- **Storage: `localStorage`, not `sessionStorage`.** The page keeps four
  keys under the `audittrace-webui:` prefix: `access_token`, `cfg`,
  `oidc_state` and `pkce_verifier`. They survive a tab close and a reload
  (the OIDC redirect needs that), so the access token stays in the
  browser until it expires (the page drops an expired token at start-up)
  or you press "Clear session". There is no refresh token, no cookie and
  no service worker, and nothing diagnostic is written to storage.
- **No build step. No external CDN.** Everything inline. Audit-friendly.
- **Default `state` + PKCE.** The page rejects code returns whose
  `state` doesn't match what was put in `localStorage` before the redirect.

The redirect URI `http://localhost:8765/*` MUST be registered on the
`audittrace-webui` client. The Keycloak realm JSON
(`keycloak/realm-audittrace.json`) ships with this URI in the client's
`redirectUris` list.

## Configuration

All four fields are editable in the page itself (top panel) so you can
re-point the harness at a different realm or memory-server without
editing code:

| Field | Default | Purpose |
|---|---|---|
| Issuer | `https://audittrace.local:30952/realms/audittrace` | Keycloak realm base URL |
| Client ID | `audittrace-webui` | Public PKCE client |
| Redirect URI | `http://localhost:8765/` | Must match a registered `redirectUris` entry |
| Scopes | `openid audittrace:query audittrace:audit memory:*` | Drives `defaultClientScopes` exposure |
| IdP hint | `google-test` (M2) | `kc_idp_hint` query param — leave blank to show the chooser |
| API base | `https://audittrace.local:30952` | `POST {API}/v1/chat/completions` |

If your hosts file doesn't map `audittrace.local`, edit it to point at
the k3s node, or change the issuer URL to whatever your gateway
exposes.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Redirect URI mismatch error from Keycloak | `http://localhost:8765/*` missing from the live `audittrace-webui` client's `redirectUris`. Re-run the kcadm provisioner step from the M2 runbook. |
| `ERR_CERT_AUTHORITY_INVALID` on the issuer URL | Browser doesn't trust the local `audittrace.local` cert. Either install the CA (`~/.config/audittrace/ca.crt`) into the browser's trust store, or accept the warning once. |
| `403 Forbidden` from `/v1/chat/completions` | Token missing the `audittrace:query` scope. Check that `defaultClientScopes` on the `audittrace-webui` client includes it (set on first creation; verify via kcadm). |
| `401 Unauthorized — Invalid issuer` | The token's `iss` claim isn't in `AUDITTRACE_KEYCLOAK_ISSUER_EXTRAS`. Double-check the chart's value matches the public Keycloak URL. |
| Chat probe shows CORS error | `webOrigins` on the client doesn't include `http://localhost:8765`. The realm ships with this in webOrigins; if missing, re-apply via kcadm. |

## Look and screenshots

The page uses the console's colours (`webui/console-palette.json` holds the values and the
fork commit they came from): light by default, dark when the operating system asks for it
(`prefers-color-scheme`; there is no toggle). The font is `Inter` where it is installed and
the system face elsewhere; the page loads no font file. The header shows the allaboutdata.eu
logo as an inline SVG, and the same SVG is the tab icon (`data:` URI): nothing is fetched.
`tests/test_webui_style.py` and `tests/test_webui_logo.py` pin all of this.
To re-render the screenshots in `docs/images/webui-style/` (headless Firefox; the script checks
its colour-scheme emulation first and refuses otherwise):

    python -m scripts.webui_screenshots --ref origin/main --name before
    python -m scripts.webui_screenshots

## Cross-references

- ADR-042 — OIDC Authorization Code + PKCE (the design pattern)
- ADR-044 — External IdP federation via Keycloak brokering (M2)
- `keycloak/realm-audittrace.json` — declares the `audittrace-webui` client
- `scripts/setup-idp-federation.sh` — provisions the brokered IdP
