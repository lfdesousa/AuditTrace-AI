# AuditTrace-AI Deployment Runbook

Zero-to-running guide for a fresh deployment. Tested on Ubuntu 24.04
(ZBook Ultra G1a, Ryzen AI MAX+ 395, ROCm 7.2).

---

## Prerequisites

| Tool | Version | Check |
|------|---------|-------|
| Docker + Compose | 27+ | `docker compose version` |
| Python | 3.12+ | `python3 --version` |
| uv (or pip) | any | `uv --version` or `pip --version` |
| mkcert | any | `mkcert --version` |
| jq | any | `jq --version` |
| llama-server | b5220+ | `llama-server --version` |

**Hardware (local inference):** 64 GB unified RAM recommended for the
three-model topology (Qwen 3.6-35B-A3B + nomic-embed-text + Mistral 7B).
32 GB works with Qwen only.

---

## Step 1: Clone and set up Python environment

```bash
git clone git@github.com:lfdesousa/AuditTrace-AI.git
cd AuditTrace-AI
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Step 2: Create Docker network

```bash
docker network create audittrace-net
```

## Step 3: Generate secrets

```bash
scripts/setup-secrets.sh
```

This creates `.env` from `.env.example` with generated passwords for
Postgres, Redis, MinIO, and ChromaDB. Review and adjust if needed.

## Step 4: Generate TLS certificates

```bash
mkdir -p certs
mkcert -install  # one-time: install local CA
mkcert -cert-file certs/sovereign.pem -key-file certs/sovereign-key.pem \
    localhost 127.0.0.1 ::1
```

Traefik reads these from the `certs/` mount. The filenames are
referenced in `traefik/dynamic.yml`.

## Step 5: Start infrastructure

```bash
# Start databases and supporting services first
docker compose up -d postgres redis chromadb minio keycloak traefik

# Wait for all health checks to pass
docker compose ps  # all should show "healthy"
```

**Expected healthy services:**
- `audittrace-postgres` — PostgreSQL 16
- `audittrace-redis` — Redis 7 (token + tool result cache)
- `audittrace-chromadb` — ChromaDB 1.5 (vector store)
- `audittrace-minio` — MinIO (S3 object storage)
- `audittrace-keycloak` — Keycloak 26 (OAuth2 / OIDC)
- `audittrace-traefik` — Traefik 3.6 (TLS termination + routing)

## Step 6: Start the memory server

```bash
docker compose up -d memory-server
```

The entrypoint script runs Alembic migrations automatically before
starting uvicorn. First start creates all tables + RLS policies.

**Verify:**
```bash
curl -sk https://localhost/health | jq .
# Expected: {"status": "ok", "version": "..."}
```

## Step 7: Provision Keycloak user

```bash
KEYCLOAK_ADMIN_PASSWORD=admin scripts/setup-human-user.sh
```

This creates:
- Public client `audittrace-opencode` with Device Flow enabled
- Realm user `demo-user` with a temporary password
- Audience mapper for `audittrace-server`

## Step 8: Device Flow login

```bash
scripts/audittrace-login
```

Follow the URL in your browser, log in as `demo-user`, change the temporary
password, and approve the consent screen. Tokens are saved to
`~/.config/audittrace/tokens.json`.

**Verify:**
```bash
BEARER=$(scripts/audittrace-login --show-unsafe)
curl -sk -H "Authorization: Bearer $BEARER" \
    https://localhost/v1/chat/completions \
    -H "Content-Type: application/json" \
    -d '{"model":"qwen","messages":[{"role":"user","content":"hello"}],"max_tokens":50}' | jq .
```

## Step 9: Index ChromaDB

```bash
# Get the user ID from the login step (needs the raw JWT payload, hence --show-unsafe)
USER_ID=$(scripts/audittrace-login --show-unsafe | python3 -c "
import sys, json, base64
t = sys.stdin.read()
payload = t.split('.')[1] + '=='
print(json.loads(base64.urlsafe_b64decode(payload))['sub'])
")

.venv/bin/python scripts/index-chromadb.py --user-id "$USER_ID"
```

This indexes ADRs, skills, and documents into ChromaDB collections
for semantic search.

## Step 10: Start LLM servers

### Main chat server (Qwen 3.6-35B-A3B)

```bash
# systemd service (recommended)
sudo systemctl start llama-server

# Or manually, through the launcher (flags = the unit's effective ExecStart,
# bound to the cni0 address with the API key — see "Step 10b" below):
scripts/start-chat-llama.sh
```

### Embedding server (nomic-embed-text)

```bash
sudo systemctl start llama-embed-server

# Or manually, through the launcher (see "Step 10b" below):
scripts/start-embed-llama.sh
```

### Summariser server (Mistral 7B)

```bash
scripts/start-summarizer-llama.sh
```

## Step 10b: llama endpoint isolation locks (LC-5 / M3-WU-4)

The host's llama-servers are not public services. Each is launched with three
locks, defined once in `scripts/llama-lock-flags.lib.sh` and used by the five
launchers `scripts/start-{chat,embed,summarizer,fleet,mistral}-llama.sh`:

| lock | flag | rule |
|---|---|---|
| bind | `--host <cni0 IPv4>` | the single cluster-facing address the pods resolve (`host.audittrace.local` → CoreDNS `NodeHosts`; `10.42.0.1` on the laptop). Read from the **kernel** (`ip -4 -o addr show cni0`), polled for at most 120 s in 2 s steps (cni0 appears about a second after k3s reports up), refused if absent, wildcard or loopback. Never `0.0.0.0`, never the DHCP LAN address. |
| key | `--api-key-file <path>` | the **path** on argv, never the value (`ps` reads every argv). Default `${SECRETS_DIR:-~/work/audittrace-private/secrets}/llama-api-key.txt`, generated by `scripts/generate-llama-api-key.sh` (`head -c 96 /dev/urandom \| base64 \| tr -dc 'A-Za-z0-9' \| head -c 48`, asserted `^[A-Za-z0-9]{48}$`; the alphabet matters because the value is exported inside a single-quoted shell template). |
| webui | `--no-webui` | no UI on a model endpoint. |

**What the bind does and does not do.** On Linux a bind selects a destination
*address*, accepted on any interface. Every process on this host and every
docker-bridge container can still reach `10.42.0.1:1143x`; the **key is the
control** against them. The bind removes the LAN address; `/health`,
`/v1/health`, `/v1/models` and `/models` stay answerable without a key (llama.cpp
exempts them; `/v1/models` discloses the model file path) — an accepted residual.
A keyless probe of `/v1/models` is therefore *not* evidence; probe
`POST /v1/chat/completions` (chat, summariser) or `POST /v1/embeddings` (embed):
401 keyless, 200 keyed, 401 with a wrong key. `GET /` is 404 on both installed
builds; `GET /index.html` is 404/404 on build 10288 and **401 keyless / 404 keyed
on build 8568** (the embed server runs 8568). The falsifier is: never 200, never
an HTML body.

**Units.** `scripts/systemd/*.service` are the versioned sources of the five units
(`llama-server` :11435, `llama-embed-server` :11436, `llama-summarizer` :11437;
`llama-fleet` :11438 and `llama-mistral-server` :11437 are dormant: definitions
only, never started or enabled). `ExecStart=` is the launcher; the launcher's
flags equal the unit's *effective* pre-LC-5 `ExecStart`
(`systemctl show -p ExecStart`, drop-ins resolved) minus `--host 0.0.0.0` plus the
three locks — pinned by `tests/fixtures/llama_live_execstart/`. Boot order is
`Wants=k3s.service` + `After=k3s.service` (never `Requires=`), `Restart=on-failure`,
`RestartSec=5s`, `StartLimitBurst=5`, `StartLimitIntervalSec=10s`. After a *k3s
reinstall* that recreates the node subnet, or a hand-edited `NodeHosts` that no
longer maps `host.audittrace.local` to the cni0 address, the pods stop reaching
the endpoints; `scripts/apply-llama-endpoint-locks.sh --verify` checks
`NodeHosts == cni0`.

**Applying (operator only, in the announced window).**

```bash
sudo scripts/apply-llama-endpoint-locks.sh --dry-run          # prints every step, changes nothing
sudo scripts/apply-llama-endpoint-locks.sh --apply            # backup, install, staged restart, verify
sudo scripts/apply-llama-endpoint-locks.sh --verify           # read-only re-check of the live state
sudo scripts/apply-llama-endpoint-locks.sh --rollback <dir>   # <dir> = the backup dir --apply printed
```

`--apply` parses the *rendered* unit files for its preflight (every Exec path
exists, every launcher's `--check` passes), backs up all five units and their
drop-ins to `<dir>/<unit>.pre-wu4/` (with a sha256 `MANIFEST`) before any change,
**renames** — never deletes — an `ExecStart=`-resetting drop-in to
`*.disabled-by-wu4-locks` (a drop-in always wins over the base unit file), installs
the units with `@SCRIPTS_DIR@` set to the checkout it runs from (re-run it from the
merged checkout after the PR lands so the units point at `main`), restarts the
three active units one at a time (embed, summariser, chat) verifying each, and
checks the *effective* state — `systemctl show -p ExecStart` is the launcher, the
running argv carries the three locks, the socket listens only on the cni0 address.
`--rollback` restores the unit files and the drop-in byte for byte and restarts the
three. Re-running `--apply` is idempotent and does not restart a unit that is
already applied and verified.

**The consumers.** The memory-server sends `Authorization: Bearer <key>` per
request from one helper (`llama_auth_headers`, `routes/_llama_client.py`) at the
chat/tool-loop, embedder and summariser call sites, from three settings
(`AUDITTRACE_LLAMA_API_KEY`, `AUDITTRACE_EMBED_API_KEY`,
`AUDITTRACE_SUMMARIZER_API_KEY`; empty = no header, so an unlocked environment keeps
working — an unlocked llama-server ignores the header, which is why the key
carrying image deploys *before* the locks). In the cluster the three come from
Vault `kv/audittrace/llm/api-key` (field `api_key`) through the memory-server's
agent template, behind `memoryServer.llmApiKey.enabled` (default `false`;
overlays `values-llm-key-on.yaml` / `values-llm-key-off.yaml`). The
`kv/data/audittrace/llm/*` read line is in the `audittrace-server` policy
unconditionally; `scripts/setup-vault.sh` applies it and seeds the key from the
host key file *through stdin* (never argv). The decision model (#459) keeps its own
key and setting (`decision_api_key`), owned by WU-459-2. Rotation = re-seed Vault,
roll the memory-server, restart the three units.

**Console egress (gate 5).** `console.networkPolicy.enabled` (default `false`,
`values-laptop.yaml` `true`, `values-netpol-off.yaml` the explicit off switch)
renders an egress NetworkPolicy for the two console pods (selector
`app.kubernetes.io/component In (librechat, librechat-bff)` + instance): kube-dns,
BFF :8766, memory-server :8765, Keycloak :8080, MongoDB :27017, istiod :15012,
Vault :8200 only when the BFF renders with the Vault agent, and the front door via
the k3s svclb pods :443 and the istio ingressgateway pods on
`console.networkPolicy.ingressGatewayTargetPort` (the Service's `https`
targetPort, 8443 here — read it with `kubectl get svc istio-ingressgateway -n
istio-system` before turning the policy on). NetworkPolicy *enforcement* on the
node is measured before the policy is turned on; where it is not enforced the key
is the only lock.

**Prometheus (operator side, sibling repo).** `/metrics` on :11435 needs the key
once locked. In `observability-stack/prometheus/prometheus.yml` give the
`llamacpp` job `authorization: {credentials_file: /etc/prometheus/llama-api-key}`
and point its target at `10.42.0.1:11435`; mount the **same** host key file read-only:
`- <SECRETS_DIR>/llama-api-key.txt:/etc/prometheus/llama-api-key:ro`. The
container runs as `nobody` (uid 65534), so the host file must be readable by it —
pick one and record it: **(a)** group-owned by a dedicated group with mode `0640`
and the container's gid mapped (`user: "65534:<gid>"`), or **(b)** mode `0644`
inside a `0700` directory (the directory, not the file, carries the secrecy). The
key is the same witness as the launchers' and Vault's, not a third copy.

## Step 11: Smoke test

```bash
# Health (no auth)
curl -sk https://localhost/health | jq .

# Authenticated chat
BEARER=$(scripts/audittrace-login --show-unsafe)
curl -sk -H "Authorization: Bearer $BEARER" \
    -H "Content-Type: application/json" \
    -H "X-Project: AuditTrace-AI" \
    -H "X-Thinking: deep" \
    https://localhost/v1/chat/completions \
    -d '{"model":"qwen3.6","messages":[{"role":"user","content":"What did ADR-025 decide?"}],"max_tokens":500}' | jq .

# Audit trail
curl -sk -H "Authorization: Bearer $BEARER" \
    https://localhost/interactions?limit=5 | jq .
```

## Step 12: Observability stack (optional)

The observability stack (Prometheus + Grafana + Loki + Tempo) runs as a
sibling compose stack in the `AiSovereignObservability` repository:

```bash
cd ~/work/AiSovereignObservability
docker compose up -d
```

Grafana: `http://localhost:3001` (admin/sovereign)
Tempo: Service graph at `http://localhost:3001/explore` → Tempo data source

---

## Teardown

```bash
# Stop everything
docker compose down

# Full teardown (removes volumes — destructive)
docker compose down -v
docker network rm audittrace-net
```

---

## Troubleshooting

### Container won't start
```bash
docker compose logs memory-server --tail 50
```

### Auth failures (401)
```bash
# Re-login
scripts/audittrace-login --logout
scripts/audittrace-login

# Mint a dev token (bypasses Device Flow)
TOKEN=$(docker exec -e CLIENT_SECRET=$(cat secrets/dev_client_secret.txt) \
    audittrace-server bash /tmp/mint-dev-jwt.sh)
```

### ChromaDB empty after rebuild
```bash
.venv/bin/python scripts/index-chromadb.py --user-id "$USER_ID"
```

### Migration failures
```bash
docker exec audittrace-server python -m alembic upgrade head
```

**Downgrade of migration 040 (`interactions.input_media`).** The downgrade refuses while any
row records an image, and says how many: dropping the column would destroy that record and make
those rows fail content-hash verification. Run it online. An offline script (`alembic downgrade
--sql`) cannot count the rows, so it fails with a message instead of emitting a `DROP`; this was
observed on 2026-11-21. A code rollback needs no downgrade: the column is nullable and the older
release never names it (see `docs/reference/audittrace/audit-record-integrity.md`, section 2, for
the effect on image rows).

### LLM server not responding
```bash
curl http://localhost:11435/health  # Qwen
curl http://localhost:11436/health  # Embeddings
curl http://localhost:11437/health  # Mistral summariser
```

---

## Kubernetes Deployment (k3s + Istio)

### Prerequisites

```bash
# Install k3s
curl -sfL https://get.k3s.io | sh -

# Install Istio
istioctl install --set profile=default -y

# Install Helm
curl https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash

# Local registry for k3s
# Add to /etc/rancher/k3s/registries.yaml:
#   mirrors:
#     "localhost:5000":
#       endpoint:
#         - "http://localhost:5000"
docker run -d -p 5000:5000 --name registry registry:2
```

### Deploy

```bash
# 1. Build and push the memory-server image
make k8s-build

# 2. Generate TLS cert for the Istio Gateway
mkcert -cert-file tls.crt -key-file tls.key audittrace.local localhost
kubectl create namespace audittrace
kubectl create secret tls audittrace-tls \
    --cert=tls.crt --key=tls.key -n audittrace

# 3. Install with secrets
make k8s-install \
    --set secrets.postgres.password=<password> \
    --set secrets.postgres.appPassword=<password> \
    --set secrets.chromadb.token=<token> \
    --set secrets.redis.password=<password> \
    --set secrets.minio.secretKey=<key> \
    --set secrets.minio.kmsKey=<key>

# 4. Wait for all pods
kubectl get pods -n audittrace -w

# 5. Add /etc/hosts entry
echo "127.0.0.1 audittrace.local" | sudo tee -a /etc/hosts

# 6. Verify
curl -sk https://audittrace.local/health
```

### Vault & Keycloak bootstrap (post-install / post-upgrade)

After `make k8s-install` (or any `helm upgrade` that adds a new Vault
policy / role or memory-scopes binding to the chart), run the bootstrap
umbrella to push the chart's expected provisioner state into Vault and
Keycloak:

```bash
# Prerequisites:
#   - Vault initialised + unsealed (vault operator init && unseal x3)
#   - VAULT_TOKEN exported (root token from `vault operator init`,
#     rotate to a less-privileged operator token after first run)
export VAULT_TOKEN="<root-or-operator-token>"

make k8s-bootstrap-secrets
```

The umbrella chains:

1. **`scripts/setup-vault.sh`** — enables KV v2 + Kubernetes auth, applies
   every `*.hcl` policy and `role-*.env` binding present in the
   `audittrace-vault-policies` ConfigMap (dynamic discovery — adding a
   new policy to `templates/vault/configmap-policies.yaml` is automatically
   picked up here), seeds initial KV secrets from `secrets/*.txt`.
2. **`scripts/setup-memory-scopes.sh`** — provisions the three OAuth2
   memory scopes (`memory:episodic:write`, `memory:procedural:write`,
   `memory:semantic:write`) on the audittrace realm and binds them to
   the relevant clients via `kcadm.sh`. Reads the Keycloak admin
   password from Vault when available.

Both scripts are **idempotent** — they check current state before
applying, so re-running is safe and prints `⊝ exists (skip)` for entries
already present.

After this command, the operator must seed Keycloak's admin password
into Vault (one-time, NOT auto-seeded for security):

```bash
vault kv put kv/audittrace/keycloak/admin password="<new-password>"
```

Then verify the cluster is in the expected state:

```bash
make verify-deploy
# Expect: 9/9 PASS — check 9 asserts ConfigMap policies/roles match Vault.
```

If the verify gate's check 9 reports drift (e.g. `policy 'X' is in
ConfigMap but missing in Vault`), re-run `make k8s-bootstrap-secrets`
and re-verify. This is the failure mode that cost half a session day on
2026-05-03 — the umbrella + drift-guard pair makes it self-healing.

### Realm roles for admin and corpus-curator scopes (before the upgrade that adds them)

From this release, two realm roles gate scopes in the `audittrace` realm. Keycloak
issues a gated scope only to a user who holds the role; a user without it still logs
in, gets a token WITHOUT that scope, and the server answers its usual `403` on the
routes that need it. There is no login error.

| Role | Gates | Held by |
|---|---|---|
| `audittrace-admin` | `audittrace:admin` | the `admin-client` service account (given by the chart), plus whoever you add |
| `corpus-curator` | the eight `memory:corpus:{decisions,skills,semantic,ai_research_papers}:{read,write}` scopes | the `admin-client` service account (given by the chart), plus whoever you add |

**Corpus read scopes on the device-flow client.** The realm files offer
`memory:corpus:{decisions,skills,semantic}:read` as OPTIONAL scopes of
`audittrace-opencode`. A realm that already exists does not re-import and the hook
Job does not add these bindings: add them by hand (Clients, `audittrace-opencode`,
Client scopes, Add client scope, type Optional), before the upgrade that ships them,
or `post-deploy-verify.sh` check 11 reports them as missing from live. A user needs
the `corpus-curator` role to be granted them, and asks for them at login with
`AUDITTRACE_EXTRA_SCOPES`.

**Before the upgrade (one time, in the Keycloak admin console).** Create the realm
role `audittrace-admin` and give it to your own user. The hook Job then finds the role
and does not recreate it. If you skip this, your next login or refresh carries no
`audittrace:admin` until the role is given. No person's identity is written into the
chart or the realm file.

**Give `corpus-curator` to ONE named user.** The shared corpus is fed by one curator, so
grant the role to exactly one person, by name, after the upgrade (the hook has created
the role by then). In the admin console, open the user, then Role mapping, then assign
`corpus-curator`; or with `kcadm.sh` (log in as a realm admin first):
`kcadm.sh add-roles -r audittrace --uusername <curator-username> --rolename corpus-curator`.
Replace `<curator-username>` with that person's login. Nothing in the chart or the
realm file names a person; the grant lives only in your Keycloak.

**Tokens issued before the gate keep the scope until they expire.** An access token
issued before the upgrade still carries `audittrace:admin`, for up to 86400 s (the
realm's default access-token lifetime, unchanged). Removing a role, logging a user
out, or setting the realm's not-before date does NOT cut such a token at the memory
server, because the server checks the signature against its cached signing keys and
does not ask Keycloak about the token. The window closes by itself.

**Optional immediate cut (your decision; nothing automates it).** Rotate the realm's
RS256 signing key: add a key provider with a higher priority, then DISABLE the old key
(making it passive is not enough). After the old key is disabled:

- the admin routes refuse an old token within 300 s, or at once after a completed
  restart of the `audittrace-memory-server` Deployment;
- on the other routes an old token can keep its admin scope for up to 600 s with no
  restart, and for up to 300 s after a completed restart, because validated identities
  are cached in Redis for up to 300 s and a restart does not clear Redis;
- for an immediate cut there too, once no pod holds the old key (restart completed, or
  300 s after disabling), delete the Redis keys matching `audittrace:token:*` on the
  release's Redis with your own Redis credential. Order matters: a flush while a pod
  still holds the old key can be undone by the next cold-path acceptance. Delete only
  that prefix, never the whole database. Nobody is logged out; each still-valid token
  pays one signature check.

Cost of the rotation: every access token signed by the old key dies, for every user
and client; they obtain new ones at the next login or refresh.

### Day-2 operations

```bash
make k8s-status       # pod + service + Istio status
make k8s-upgrade      # apply values changes
make k8s-template     # dry-run template rendering

# Istio analysis
istioctl analyze -n audittrace

# Check mTLS is enforced
istioctl proxy-config clusters -n audittrace deploy/audittrace-memory-server

# Verify ZTA: direct pod access should be denied
kubectl exec -n audittrace deploy/audittrace-redis -- redis-cli ping
# Expected: connection refused (AuthorizationPolicy blocks non-SPIFFE sources)
```

### Cutting a new release (ADR-055)

Two single-source-of-truth pin sites: `pyproject.toml::version` + `charts/audittrace/Chart.yaml::appVersion`. Bumping them is the only manual release action.

```bash
# 1. Bump pyproject + Chart.yaml::appVersion atomically + regenerate
#    OpenAPI snapshot + run the drift gate. No commit/tag yet.
make release VERSION=1.0.14

# 2. Review the diff (printed by the target). Should touch:
#      pyproject.toml
#      charts/audittrace/Chart.yaml
#      docs/reference/audittrace/openapi.yaml
#      tests/fixtures/openapi.snapshot.yaml

# 3. Commit + open release PR + merge.
git add pyproject.toml charts/audittrace/Chart.yaml \
        docs/reference/audittrace/openapi.yaml tests/fixtures/openapi.snapshot.yaml
git commit -m "chore(release): v1.0.14"
git push -u origin release/v1.0.14
# … open PR, get review, merge.

# 4. Tag on main + push.
git checkout main && git pull --ff-only
git tag -a v1.0.14 -m "v1.0.14 — <release headline>"
git push origin v1.0.14

# 5. Build + push image with the tag (image tag MUST match git tag).
docker build -t localhost:5000/audittrace/memory-server:v1.0.14 .
docker push localhost:5000/audittrace/memory-server:v1.0.14

# 6. Helm upgrade.
helm upgrade audittrace ./charts/audittrace -n audittrace \
    --reset-then-reuse-values \
    --set memoryServer.image.tag=v1.0.14

# 7. Verify the running pod self-identifies as v1.0.14:
curl -sk --resolve audittrace.local:443:127.0.0.1 \
    https://audittrace.local/health | jq '.version'
# Expected: "1.0.14"
```

**Pre-ADR-055 history (don't repeat):** prior to v1.0.14, the litany required bumping four sites in lockstep (`pyproject.toml`, `models.py`, `server.py` fallback, `values.yaml::OTEL_RESOURCE_ATTRIBUTES service.version`). At least three drift incidents shipped (v1.0.10→v1.0.11 metadata mismatch, OTEL service.version frozen at 1.0.0 across 12 releases, v1.0.13 image self-reporting as v1.0.11). ADR-055 collapsed the duplication; `make release` is the new ritual.

If you DO end up with a drifted release (e.g. tag mismatched against pyproject), `tests/test_version_drift.py::test_chart_appversion_matches_pyproject_version` fails CI before the merge — by design.

### Upgrading the release — which Helm flag when

Two distinct upgrade scenarios appear in day-to-day work; picking the wrong flag surfaces as a cryptic `nil pointer evaluating interface {}.enabled` error.

**Scenario A — values unchanged since last install (just re-deploying).**
Pass your values file explicitly with `-f`. This is what `make k8s-upgrade` does:
```bash
helm upgrade $RELEASE $CHART_DIR -f $VALUES_FILE -n $NAMESPACE
```

**Scenario B — quick iteration: change ONE value (e.g., bump image tag) but keep everything else.**
Use `--reset-then-reuse-values` (Helm ≥ 3.14) + `--set`. The reason plain `--reuse-values` is NOT the right answer here: it reuses only the *user-supplied* values from the prior release and ignores NEW default values added to `values.yaml` since then. The moment the chart grows a new top-level block (e.g., `memoryServer.summariser` added 2026-04-18), `--reuse-values` produces a deployment where the new defaults are missing and the templates error out. `--reset-then-reuse-values` merges the chart's new defaults with the prior user-supplied values, which is what an iterating operator actually wants:
```bash
helm upgrade $RELEASE $CHART_DIR \
  --reset-then-reuse-values \
  --set memoryServer.image.tag=$TAG \
  -n $NAMESPACE
```

**Scenario C — structural chart changes AND you want to rewrite user values.**
Pass a fresh values file with `-f` (Scenario A semantics). Helm always accepts the file as the authoritative source.

**If you hit `nil pointer evaluating interface {}.enabled` or similar on a `helm upgrade`, assume Scenario B above was your intent — retry with `--reset-then-reuse-values`.**

### ⚠️ Never run raw `helm upgrade` — always go through `make k8s-rolling-image TAG=...`

`make k8s-rolling-image TAG=v1.0.X` (and its sibling `make k8s-upgrade`) wrap the helm command with **`make deploy-preflight`** — six gates that catch deploy-time failure classes before they hit the cluster:

1. `helm lint` — chart syntax + values shape.
2. `helm template` — every manifest renders to valid YAML.
3. `kubectl apply --dry-run=server` — admission-webhook acceptance.
4. **Vault Agent injector probe** — synthetic-pod admission test catches the auto-tls-CA drift class (2026-05-03 incident; bit us again 2026-05-09 during PR3/PR4 deploys).
5. **istiod readiness probe** — control-plane Ready replicas + endpoints + `/ready` exec (2026-05-04 incident class — pods admit with sidecar but never bootstrap SPIFFE identity, recovers only via k3s restart).
6. **Anti-affinity deadlock probe** — strict podAntiAffinity replicaCount vs node count (single-node cluster deadlock class — pods sit Pending forever).

Bypassing the preflight by running `helm upgrade` directly cost time twice on 2026-05-09 (Vault-injector race recovered via `kubectl delete pod` after each helm upgrade). Don't do it. The preflight is fast (≤30 s typically) and the failure modes it catches are 30+-min recovery loops.

```bash
# YES — gated upgrade with preflight
make k8s-rolling-image TAG=v1.0.16

# NO — bypasses preflight (avoid)
helm upgrade audittrace ./charts/audittrace --set memoryServer.image.tag=v1.0.16
```

If a preflight gate fails, the helm command never fires; the failure mode and a one-line recovery hint print to stderr.

### PAdES trust store — bootstrap and refresh (ADR-052 + ADR-053)

After a fresh `helm install` (or any chart upgrade that bumps `pyhanko[etsi]`), the in-cluster trust store is empty until an operator runs the refresh. Without it, every signed PDF flags `signed_untrusted` because the chain doesn't terminate at any configured root. The refresh walks the EU LOTL + Swiss federal TSL and persists ~900 qualified-signature CAs to MinIO.

**Default composition** (per `values.yaml`): `composite` builder running `[eu_lotl, swiss_tsl]` in order. Coverage is EU eIDAS qualified TSPs (~887 CAs across 27 member states) plus Swiss federal TSL qualified TSPs (SwissSign, Swisscom, QuoVadis, Swiss Government — ~10 CAs).

**Manual refresh** (works on any deploy; the audit signal of choice for ad-hoc operator action):

```bash
# 1. Mint an admin-scoped JWT (one-time interactive Device Flow per ADR-032).
scripts/audittrace-login --scope audittrace:admin
BEARER=$(jq -r .access_token < ~/.config/audittrace/tokens.json)

# 2. Refresh — walks EU LOTL (~22 s) + Swiss TSL (~3 s).
curl -sk --resolve audittrace.local:443:127.0.0.1 \
     -H "Authorization: Bearer $BEARER" \
     -X POST --max-time 300 \
     https://audittrace.local/system/trust-store/refresh

# Expect: HTTP 200 + TrustStoreMetadata JSON with builder_id="eu_lotl+swiss_tsl"
# and cert_count ≈ 897 (varies as TSPs join/leave the lists).

# 3. Read state any time:
curl -sk --resolve audittrace.local:443:127.0.0.1 \
     -H "Authorization: Bearer $BEARER" \
     https://audittrace.local/system/trust-store
```

**Helm post-install hook** (opt-in; default disabled until creds are wired):

```yaml
# values-local.yaml or your overlay
memoryServer:
  trustStore:
    bootstrap:
      enabled: true
      credentialsSecret: audittrace-trust-store-refresh-creds
```

The hook fires after each `helm install` / `helm upgrade` and hits `/system/trust-store/refresh` with a service-account JWT. Pre-requisite: a k8s Secret `<release>-trust-store-refresh-creds` containing `client_id` + `client_secret` for a Keycloak service-account client whose service-account user has the `audittrace:admin` scope. Provision via `kcadm.sh` (mirror the `setup-memory-scopes.sh` script's pattern) — left out of `make k8s-bootstrap-secrets` because the credentials are operator-supplied, not auto-generated.

**Failure modes:**

- **HTTP 502 with `trust_store_build_failed`** — one or more inner builders couldn't run. Common causes: EU LOTL endpoint outage (`https://ec.europa.eu/tools/lotl/eu-lotl.xml`), Swiss TSL endpoint outage (`https://trustedlist.tsl-switzerland.ch/tsl-ch.xml`), or `pyhanko[etsi,async-http]` extras missing in the image. Composite is best-effort: if at least one inner builder succeeds the bundle persists with a partial cert_count; if every inner fails the previous bundle in MinIO stays in place (validator continues to use the cached state).
- **HTTP 502 with `TSL signature validation failed`** — the Swiss TSLO cert vendored in the chart is stale relative to OFCOM's current signing key, or the TSL was tampered in transit. Action: pull the updated DER from `https://trustedlist.tsl-switzerland.ch/tsl-signer-certificate/CH-TL-cert-DER.cer`, OOB-verify the SHA-1 against `https://uri.tsl-switzerland.ch/TrstSvc/TrustedList/schemerules/CH/index.html`, replace `charts/audittrace/trust-store/swiss-federal-tsl/CH-TL-cert.der` in the chart, ship a new release.
- **HTTP 500 with `trust_store_persist_failed`** — Provider write failed. Usually MinIO connectivity. Inspect with `kubectl logs deploy/audittrace-memory-server -c memory-server --tail=200 | grep trust-store` for the underlying cause.

**Validating the result:**

After a successful refresh, re-index a signed PDF and check the manifest:

```bash
curl -sk --resolve audittrace.local:443:127.0.0.1 \
     -H "Authorization: Bearer $BEARER" \
     -X POST "https://audittrace.local/memory/index?file=episodic/<your-signed.pdf>&collections=ai_research_papers"

curl -sk --resolve audittrace.local:443:127.0.0.1 \
     -H "Authorization: Bearer $BEARER" \
     "https://audittrace.local/memory/episodic" | \
     jq '.items[] | select(.key | contains("<your-signed.pdf>")) | .signature_status'

# Expected for a current-cert EU- or CH-recognised qualified-signature
# PDF: "signed_valid".
# Expected for an expired-cert PDF: "signed_untrusted" (basic PAdES
# validation rejects expired chains; LTV is ADR-054 territory).
# Expected for a tampered PDF: "signed_tampered".
# Expected for a self-signed-by-unknown-CA PDF: "signed_untrusted".
```
