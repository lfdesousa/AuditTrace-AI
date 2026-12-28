#!/usr/bin/env bash
# Operator-run idempotent script — configures Vault after `vault operator
# init/unseal`. Reads policy + role definitions from the cluster
# ConfigMap (audittrace-vault-policies, shipped by ADR-043 §8), seeds
# initial secrets from secrets/*.txt files, applies via `vault` CLI
# inside the vault-0 pod.
#
# Pre-requisites:
#   1. helm install/upgrade with --set vault.enabled=true
#   2. vault-0 pod running and INITIALISED (operator ran `vault operator
#      init` and saved the shamir keys + root token)
#   3. vault-0 pod UNSEALED (operator ran `vault operator unseal` 3x)
#   4. VAULT_TOKEN exported in operator's environment (the root token
#      from step 2; rotate to a less-privileged operator token after
#      bootstrap)
#
# Usage:
#   export VAULT_TOKEN="<root-token-from-init>"
#   export AUDITTRACE_NAMESPACE="audittrace"      # default
#   export AUDITTRACE_RELEASE="audittrace"        # default
#   export KUBECONFIG=<the cluster you mean>      # pin it, never inherit it
#   export AUDITTRACE_EXPECTED_NODE=<node name>   # REQUIRED (and/or
#                                                 # AUDITTRACE_EXPECTED_CONTEXT);
#                                                 # mismatch = exit 2, no Vault call
#   ./scripts/setup-vault.sh
#
# PER-ROUTE UPSTREAM KEY -- two narrow modes (nothing else is written or read
# beyond the lines named; a full run does NOT seed route keys):
#   AUDITTRACE_ROUTE_KEY_FILES="name=/abs/file ..." ./scripts/setup-vault.sh --route-keys-only
#       seeds kv/audittrace/llm/routes/<name> (key api_key) through stdin, and
#       refuses, writing nothing, when a file may hold the shared llama key.
#   AUDITTRACE_ROUTE_KEY_FILES="name=/abs/file ..." ./scripts/setup-vault.sh --route-keys-check
#       reads only the METADATA of each path; prints one `route-key present:` line
#       per name, only after Vault answered. Both run the target guard first.
# Any other argument, or a second one, exits 2 before any kubectl call.
#
# ORDER with a chart change that adds Vault policies/roles (F39: redis-server,
# librechat; roles redis, librechat). This script reads them from the in-cluster
# ConfigMap <release>-vault-policies, but the same upgrade restarts workloads that
# log in with the new roles. So the ConfigMap goes in FIRST, alone:
#   helm template <release> charts/audittrace -n <ns> \
#     <the upgrade's -f files and the two client --set switches> \
#     --set vault.enabled=true \
#     --set secrets.minio.secretKey=render-only --set secrets.minio.kmsKey=render-only \
#     --set secrets.chromadb.token=render-only \
#     --set secrets.keycloak.adminPassword=render-only \
#     --set secrets.postgres.appPassword=render-only \
#     --set secrets.postgres.password=render-only \
#     --set secrets.redis.password=render-only \
#     --set secrets.summariser.password=render-only \
#     --set externalLLM.host=llm.test.invalid \
#     --set observability.external.langfuseHost=langfuse.test.invalid \
#     --set observability.external.tempoHost=tempo.test.invalid \
#     --set observability.external.lokiHost=loki.test.invalid \
#     -s templates/vault/configmap-policies.yaml | kubectl apply -f -
# The extra --set lines are needed because helm evaluates every template before -s
# filters, and the laptop upgrade takes vault.enabled and the secrets.* values from
# the stored release (--reset-then-reuse-values), not from its own flags. The
# ConfigMap holds no secret, so the render-only placeholders are safe.
# then this script, then the full helm upgrade (helm adopts the same ConfigMap).
#
# Idempotent. Safe to re-run. Each step checks current Vault state
# before applying.
#
# See ADR-043 §5 (KV path conventions) and §8 (provisioning).

set -euo pipefail

# Arguments are parsed BEFORE any kubectl call: a typo must never run the full
# seed (which re-writes every path from SECRETS_DIR).
ROUTE_MODE=""
if [[ "$#" -gt 0 ]]; then
  if [[ "$#" -ne 1 ]]; then
    echo "❌ setup-vault.sh takes no argument or exactly one of --route-keys-only / --route-keys-check." >&2
    exit 2
  fi
  case "$1" in
    --route-keys-only | --route-keys-check) ROUTE_MODE="$1" ;;
    *)
      echo "❌ unknown argument '$1'; expected --route-keys-only or --route-keys-check, or none." >&2
      exit 2
      ;;
  esac
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# SECRETS_DIR honours an operator override so seed material can live
# outside the repo (recommended: ~/work/audittrace-private/secrets/).
# Default preserves the legacy in-repo location for back-compat.
SECRETS_DIR="${SECRETS_DIR:-${SCRIPT_DIR}/../secrets}"

NAMESPACE="${AUDITTRACE_NAMESPACE:-audittrace}"
RELEASE="${AUDITTRACE_RELEASE:-audittrace}"
VAULT_POD="${RELEASE}-vault-0"
POLICIES_CM="${RELEASE}-vault-policies"

if [[ -z "${VAULT_TOKEN:-}" ]]; then
  echo "❌ VAULT_TOKEN not set. Export the root token from vault operator init."
  exit 1
fi

# --- target guard (fail closed; runs before ANY cluster or Vault call) ------
# This script acts on whatever cluster kubectl reaches (the KUBECONFIG of the
# shell). 2026-12-13: a terminal carried another cluster's KUBECONFIG and a whole
# afternoon of Vault commands went to the wrong Vault. So the operator must name
# the target, and it must match the live one:
#   AUDITTRACE_EXPECTED_NODE     a node name that must be in the live node list
#   AUDITTRACE_EXPECTED_CONTEXT  the live `kubectl config current-context`
# At least one is required; each one that is set must match; a kubectl that
# fails counts as a mismatch. Exit 2, no Vault call.
EXPECTED_NODE="${AUDITTRACE_EXPECTED_NODE:-}"
EXPECTED_CONTEXT="${AUDITTRACE_EXPECTED_CONTEXT:-}"
if [[ -z "${EXPECTED_NODE}" && -z "${EXPECTED_CONTEXT}" ]]; then
  echo "❌ refusing to run: set AUDITTRACE_EXPECTED_NODE (and/or AUDITTRACE_EXPECTED_CONTEXT) to the cluster you mean, and pin KUBECONFIG." >&2
  exit 2
fi
if [[ -n "${EXPECTED_CONTEXT}" ]]; then
  live_context="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "${live_context}" != "${EXPECTED_CONTEXT}" ]]; then
    echo "❌ refusing to run: expected kubectl context '${EXPECTED_CONTEXT}', live context is '${live_context}'." >&2
    exit 2
  fi
fi
if [[ -n "${EXPECTED_NODE}" ]]; then
  live_nodes="$(kubectl get nodes -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || true)"
  node_ok=0
  for live_node in ${live_nodes}; do
    if [[ "${live_node}" == "${EXPECTED_NODE}" ]]; then node_ok=1; fi
  done
  if [[ "${node_ok}" -ne 1 ]]; then
    echo "❌ refusing to run: expected node '${EXPECTED_NODE}', live nodes are '${live_nodes}'." >&2
    exit 2
  fi
fi
# --- end target guard -------------------------------------------------------

# kubectl exec helpers. NO secret is ever placed on an argv (the host's, kubectl's
# or the pod's): the root token travels as the FIRST LINE of the exec's stdin, and
# a fixed, secret-free `sh -c` template inside the pod reads it into VAULT_TOKEN
# (environment only, never an argument) and then `exec`s vault, which sees the
# rest of stdin. `printf` is a bash builtin, so the token is not in any host
# process's argv either.
#
#   vault_exec ARGS...        token only (no payload)
#   vault_exec_stdin ARGS...  token line, then this function's own stdin as the
#                             payload (policy HCL, a KV JSON object, a value)
VAULT_POD_SH='IFS= read -r VAULT_TOKEN && export VAULT_TOKEN && exec vault "$@"'

vault_exec() {
  printf '%s\n' "${VAULT_TOKEN}" \
    | kubectl -n "${NAMESPACE}" exec -i "${VAULT_POD}" -- \
        sh -c "${VAULT_POD_SH}" vault "$@"
}

vault_exec_stdin() {
  { printf '%s\n' "${VAULT_TOKEN}"; cat; } \
    | kubectl -n "${NAMESPACE}" exec -i "${VAULT_POD}" -- \
        sh -c "${VAULT_POD_SH}" vault "$@"
}

# Read a key from the policies ConfigMap.
cm_get() {
  kubectl -n "${NAMESPACE}" get configmap "${POLICIES_CM}" \
    -o jsonpath="{.data.${1}}"
}

# List ConfigMap data keys matching a glob-ish pattern. Returns one
# key per line, in lexical order. Implementation: pull the full data
# block as JSON, list its keys, filter by suffix/prefix in awk so we
# don't depend on jq (which is not on the operator's PATH by default).
cm_keys_matching() {
  local pattern="$1"  # e.g. ".hcl" or "role-"
  kubectl -n "${NAMESPACE}" get configmap "${POLICIES_CM}" \
    -o go-template='{{range $k, $_ := .data}}{{$k}}{{"\n"}}{{end}}' \
    | grep -E "${pattern}" | sort
}

# --- PER-ROUTE UPSTREAM KEY: the route-key modes (exit here) ---------
# Every entry is validated, and every refusal rule checked, BEFORE the first
# write. Values are compared with the [[ ]] builtin and never reach an argv.
ROUTE_NAMES=()
ROUTE_FILES=()

refuse_route() {
  echo "❌ REFUSE: $1 (nothing was written)" >&2
  exit 1
}

parse_route_entries() {
  local entry name
  local -a entries=()
  read -r -a entries <<<"${AUDITTRACE_ROUTE_KEY_FILES:-}" || true
  [[ "${#entries[@]}" -gt 0 ]] || refuse_route "AUDITTRACE_ROUTE_KEY_FILES names no name=/absolute/file entry"
  for entry in "${entries[@]}"; do
    [[ "${entry}" == *=* ]] || refuse_route "entry '${entry}' is not name=/absolute/file"
    name="${entry%%=*}"
    [[ "${name}" =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || refuse_route "route name '${name}' is not ^[a-z0-9][a-z0-9-]{0,62}$"
    ROUTE_NAMES+=("${name}")
    ROUTE_FILES+=("${entry#*=}")
  done
}

strip_file() { tr -d '[:space:]' <"$1"; }

# The value Vault holds for the shared key, stripped, on stdout. Empty ONLY when
# Vault says there is no value at this path; every other failure refuses.
vault_shared_key() {
  local out err rc=0
  # stdout only: a kubectl warning on stderr must not corrupt the JSON.
  out="$(vault_exec kv get -format=json "${KV_MOUNT}/audittrace/llm/api-key" 2>/dev/null)" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    err="$(vault_exec kv get -format=json "${KV_MOUNT}/audittrace/llm/api-key" 2>&1 >/dev/null)" || true
    if [[ "${rc}" -eq 2 && "${err}" == *"No value found at ${KV_MOUNT}/data/audittrace/llm/api-key"* ]]; then
      return 0
    fi
    return 1
  fi
  printf '%s' "${out}" | python3 -c '
import json, sys
value = json.load(sys.stdin)["data"]["data"]["api_key"]
sys.stdout.write("".join(value.split()))
' 2>/dev/null || return 1
}

route_keys_only() {
  local shared_file="${SECRETS_DIR}/llama-api-key.txt" shared_dir shared vault_value file real value i
  local -a values=()
  [[ -f "${shared_file}" && -r "${shared_file}" ]] || refuse_route "${shared_file} (the shared llama key) is not readable, so a route key cannot be proved different"
  shared="$(strip_file "${shared_file}")"
  [[ -n "${shared}" ]] || refuse_route "${shared_file} is empty"
  shared_dir="$(realpath -e -- "${SECRETS_DIR}")" || refuse_route "SECRETS_DIR cannot be resolved"
  vault_value="$(vault_shared_key)" || refuse_route "the shared key at ${KV_MOUNT}/audittrace/llm/api-key could not be read from Vault"
  for i in "${!ROUTE_NAMES[@]}"; do
    file="${ROUTE_FILES[$i]}"
    [[ "${file}" == /* ]] || refuse_route "'${file}' is not an absolute path"
    [[ -f "${file}" && -r "${file}" && -s "${file}" ]] || refuse_route "'${file}' is not a readable, non-empty file"
    real="$(realpath -e -- "${file}")" || refuse_route "'${file}' cannot be resolved"
    [[ "${real}" != "${shared_dir}"/* ]] || refuse_route "'${file}' is inside SECRETS_DIR, the shared key's folder"
    value="$(strip_file "${file}")"
    [[ "${value}" =~ ^[A-Za-z0-9._~+/=-]{20,512}$ ]] || refuse_route "'${file}' does not match ^[A-Za-z0-9._~+/=-]{20,512}$"
    [[ "${value}" != "${shared}" ]] || refuse_route "'${file}' holds the shared llama key"
    [[ "${value}" != "${vault_value}" ]] || refuse_route "'${file}' holds the value Vault keeps at llm/api-key"
    values+=("${value}")
  done
  for i in "${!ROUTE_NAMES[@]}"; do
    printf '%s' "${values[$i]}" \
      | vault_exec_stdin kv put "${KV_MOUNT}/audittrace/llm/routes/${ROUTE_NAMES[$i]}" "api_key=-" >/dev/null
    echo "  ✓ ${KV_MOUNT}/audittrace/llm/routes/${ROUTE_NAMES[$i]} (value via stdin, not printed)"
  done
}

route_keys_check() {
  local name
  for name in "${ROUTE_NAMES[@]}"; do
    vault_exec kv metadata get "${KV_MOUNT}/audittrace/llm/routes/${name}" >/dev/null \
      || { echo "❌ no key at ${KV_MOUNT}/audittrace/llm/routes/${name}" >&2; exit 1; }
    echo "route-key present: ${KV_MOUNT}/audittrace/llm/routes/${name}"
  done
}

if [[ -n "${ROUTE_MODE}" ]]; then
  parse_route_entries
  KV_MOUNT="$(cm_get 'kv-mount\.env' | grep '^mount=' | cut -d= -f2)"
  case "${ROUTE_MODE}" in
    --route-keys-only) route_keys_only ;;
    --route-keys-check) route_keys_check ;;
  esac
  exit 0
fi

echo "🔐 setup-vault.sh — configuring Vault for AuditTrace-AI"
echo "   namespace=${NAMESPACE}"
echo "   release=${RELEASE}"
echo "   vault pod=${VAULT_POD}"

# --- 0. Confirm Vault is reachable + unsealed ------------------------
echo "▶ Checking Vault status..."
status=$(vault_exec status -format=json 2>/dev/null || true)
if [[ -z "${status}" ]]; then
  echo "❌ Vault not reachable. Is the pod running?"
  exit 1
fi
sealed=$(printf '%s' "${status}" | python3 -c "import sys,json;print(json.load(sys.stdin)['sealed'])")
if [[ "${sealed}" != "False" ]]; then
  echo "❌ Vault is sealed. Run 'vault operator unseal' first."
  exit 1
fi
echo "  ✓ Vault unsealed"

# --- 1. Enable KV v2 secret engine -----------------------------------
KV_MOUNT="$(cm_get 'kv-mount\.env' | grep '^mount=' | cut -d= -f2)"
echo "▶ Ensuring KV v2 mount at '${KV_MOUNT}/'..."
if vault_exec secrets list -format=json | grep -q "\"${KV_MOUNT}/\""; then
  echo "  ✓ already enabled (skip)"
else
  vault_exec secrets enable -path="${KV_MOUNT}" -version=2 kv >/dev/null
  echo "  ✓ enabled"
fi

# --- 2. Enable Kubernetes auth method --------------------------------
echo "▶ Ensuring kubernetes auth method..."
if vault_exec auth list -format=json | grep -q '"kubernetes/"'; then
  echo "  ✓ already enabled (skip)"
else
  vault_exec auth enable kubernetes >/dev/null
  echo "  ✓ enabled"
fi

# --- 3. Configure Kubernetes auth method -----------------------------
# IMPORTANT: We deliberately DO NOT pass token_reviewer_jwt. When that
# field is unset, Vault's kubernetes auth backend reads the projected
# SA token from /var/run/secrets/kubernetes.io/serviceaccount/token on
# every TokenReview call. Kubernetes auto-rotates that file, so the
# token is always fresh. The alternative — passing the file content
# at config-write time — captures a SNAPSHOT of the JWT that becomes
# stale as soon as vault-0 is recreated (or even just rolls), and
# every kubernetes-auth login then 403s with "permission denied"
# until an operator re-runs this script.
#
# Verified 2026-04-25 on the live cluster: with token_reviewer_jwt
# unset, vault-0 can be deleted and recreated without breaking auth
# for any workload. setup-vault.sh becomes a one-time install step.
#
# (If a deployment ALREADY has a stale token_reviewer_jwt cached
# from a previous run of an older script version, this same write
# clears it: omitting the field on a write replaces the field with
# its default — empty — which sets token_reviewer_jwt_set=false.)
echo "▶ Configuring kubernetes auth method..."
vault_exec write auth/kubernetes/config \
  kubernetes_host="https://kubernetes.default.svc" \
  kubernetes_ca_cert=@/var/run/secrets/kubernetes.io/serviceaccount/ca.crt \
  >/dev/null
echo "  ✓ configured (token_reviewer_jwt left unset — Vault reads SA token live)"

# --- 4. Apply policies -----------------------------------------------
#
# Discover policy names from the ConfigMap's `*.hcl` keys instead of
# hardcoding a list. The previous approach lost a chart upgrade on
# 2026-05-03: a new `memory-scopes-job.hcl` policy landed in the CM
# but the script's hardcoded loop didn't include it, so Vault was
# never told the role existed → vault-agent in the post-upgrade Job
# got "RBAC: access denied" and the helm hook failed. With dynamic
# discovery, adding a new entry to `templates/vault/configmap-policies.yaml`
# is automatically picked up on the next `setup-vault.sh` run.
echo "▶ Applying policies..."
policies=$(cm_keys_matching '\.hcl$' | sed 's/\.hcl$//')
if [[ -z "${policies}" ]]; then
  echo "❌ No *.hcl keys found in ${POLICIES_CM}." >&2
  exit 1
fi
for policy in ${policies}; do
  printf '%s' "$(cm_get "${policy}\.hcl")" \
    | vault_exec_stdin policy write "${policy}" - >/dev/null
  echo "  ✓ ${policy}"
done

# --- 5. Apply role bindings ------------------------------------------
#
# Same dynamic-discovery shape — every `role-*.env` key in the CM
# becomes a Vault Kubernetes-auth role with the given properties.
echo "▶ Applying role bindings..."
roles=$(cm_keys_matching '^role-.*\.env$' | sed -E 's/^role-(.*)\.env$/\1/')
if [[ -z "${roles}" ]]; then
  echo "❌ No role-*.env keys found in ${POLICIES_CM}." >&2
  exit 1
fi
for role in ${roles}; do
  # Convert env-style ConfigMap data to vault write key=value args.
  args=$(cm_get "role-${role}\.env" | grep -v '^$' | tr '\n' ' ')
  # shellcheck disable=SC2086
  vault_exec write "auth/kubernetes/role/${role}" ${args} >/dev/null
  echo "  ✓ ${role}"
done

# --- 6. Seed initial secrets from secrets/*.txt ----------------------
# Operator-supplied seed values. Reads from the repo's secrets/ dir,
# matching the existing scripts/setup-secrets.sh convention.
echo "▶ Seeding initial KV secrets from ${SECRETS_DIR}..."

# Print ONE KV JSON object on stdout, built from host files: each argument is
# KEY=FILE (a file under SECRETS_DIR). The python3 argv carries key names and file
# names only; the values are read from the files and written to stdout, which the
# caller pipes to `vault kv put <path> -` (JSON on stdin). Trailing newlines are
# stripped, as `$(cat file)` did.
kv_json_from_files() {
  python3 -c '
import json, sys
secrets_dir, pairs = sys.argv[1], sys.argv[2:]
out = {}
for pair in pairs:
    key, _, name = pair.partition("=")
    with open(secrets_dir + "/" + name, encoding="utf-8") as fh:
        out[key] = fh.read().rstrip("\n")
sys.stdout.write(json.dumps(out))
' "${SECRETS_DIR}" "$@"
}

# Print {"<key>": <stdin>} as JSON on stdout (the value is read from stdin, so it
# is never on any argv).
kv_json_from_stdin() {
  python3 -c '
import json, sys
sys.stdout.write(json.dumps({sys.argv[1]: sys.stdin.read()}))
' "$1"
}

seed_kv() {
  local path="$1"; shift
  for kv in "$@"; do
    local file="${kv##*=}"
    if [[ ! -f "${SECRETS_DIR}/${file}" ]]; then
      echo "  ⊝ skipped ${path} (missing ${SECRETS_DIR}/${file})"
      return 0
    fi
  done
  kv_json_from_files "$@" \
    | vault_exec_stdin kv put "${KV_MOUNT}/audittrace/${path}" - >/dev/null
  echo "  ✓ ${KV_MOUNT}/audittrace/${path} (values via stdin, not printed)"
}

# LC-5 / M3-WU-4 -- seed ONE value from a host file through STDIN
# (`vault kv put ... key=-` reads the value from stdin). seed_kv above also sends
# its values as one JSON object on stdin; this variant additionally validates the
# value against an allow-list, because the llama key is exported inside a
# single-quoted shell template. The value must match
# ^[A-Za-z0-9._~+/=-]{20,512}$ (the RFC 6750 b64token alphabet, bounded; the
# generated shape [A-Za-z0-9]{48} of scripts/generate-llama-api-key.sh is a
# subset): it is exported inside a single-quoted shell template (PM-4), so the
# class must never gain a quote, a space, a backtick, a dollar or a backslash.
# Whitespace (the trailing newline) is stripped before the put.
seed_kv_stdin() {
  local path="$1" key="$2" file="$3"
  if [[ ! -f "${SECRETS_DIR}/${file}" ]]; then
    echo "  ⊝ skipped ${path} (missing ${SECRETS_DIR}/${file})"
    return 0
  fi
  local value
  value="$(tr -d '[:space:]' < "${SECRETS_DIR}/${file}")"
  if [[ ! "${value}" =~ ^[A-Za-z0-9._~+/=-]{20,512}$ ]]; then
    echo "  ❌ ${SECRETS_DIR}/${file} does not match ^[A-Za-z0-9._~+/=-]{20,512}$; refusing to seed ${path}" >&2
    return 1
  fi
  printf '%s' "${value}" | vault_exec_stdin kv put "${KV_MOUNT}/audittrace/${path}" "${key}=-" >/dev/null
  echo "  ✓ ${KV_MOUNT}/audittrace/${path} (value via stdin, not printed)"
}

seed_kv postgres/superuser password=postgres_password.txt
seed_kv postgres/app password=postgres_password.txt
seed_kv summariser/db password=postgres_password.txt
seed_kv redis/main password=redis_password.txt
# F39 -- the two Redis ACL users' passwords (values-redis-acl*.yaml). Host files
# the operator generates (hex only: the console's is embedded in a redis:// URI):
#   openssl rand -hex 24 > secrets/redis_memory_server_password.txt   (mode 0600)
#   openssl rand -hex 24 > secrets/redis_console_password.txt          (mode 0600)
# redis/main stays the `default` user's password (synced from the bitnami Secret
# below). A missing file skips the seed (seed_kv), as for every other path.
seed_kv redis/memory-server password=redis_memory_server_password.txt
seed_kv redis/console password=redis_console_password.txt
seed_kv chromadb/main token=chroma_token.txt
seed_kv minio/root secret_key=minio_secret_key.txt kms_master_key=minio_kms_key.txt
# LC-5 / M3-WU-4 -- the shared llama API key (the host key file every llama
# launcher reads with --api-key-file; ONE value, two agreeing witnesses).
seed_kv_stdin llm/api-key api_key llama-api-key.txt
# WP-13 -- the Langfuse key pair. The two host files live ONLY under SECRETS_DIR
# (audittrace-private/secrets/, mode 0600, no trailing newline); the chart never
# carries them. A missing file skips the seed (seed_kv) -- the deployer then runs
# `vault kv metadata get kv/audittrace/langfuse/keys` (no values) before pass 2.
seed_kv langfuse/keys public_key=langfuse-public-key.txt secret_key=langfuse-secret-key.txt

# ── ADR-048 PR-B7 — MinIO IAM split (audittrace_app + content_control) ──
# Two scoped users provisioned by `charts/audittrace/templates/minio/
# job-bucket-init.yaml` on every helm upgrade. Memory-server's MinIO
# client uses audittrace_app (DENY on GET quarantine/*). Content-control's
# MinIO client uses content_control (GET+DELETE quarantine/, PUT
# episodic/papers/ only).
#
# The username files are typically static literals
# ("audittrace_app" / "content_control"); the password files are
# operator-generated random secrets, gitignored alongside
# minio_secret_key.txt etc.
seed_kv minio/audittrace_app \
  username=minio_audittrace_app_user.txt \
  password=minio_audittrace_app_password.txt
seed_kv minio/content_control \
  username=minio_content_control_user.txt \
  password=minio_content_control_password.txt

# ── ADR-048 PR-B2 — Docker Hub Pro PAT + content-control paths ────────
# Docker Hub PAT for the cluster's imagePullSecret (rendered by
# secrets/secret-dockerhub-pull.yaml). Operator drops the PAT into
# secrets/docker_hub_pat.txt (gitignored; .example template
# committed) and re-runs setup-vault.sh.
seed_kv docker-hub/pat username=docker_hub_username.txt pat=docker_hub_pat.txt

# ── ADR-057 PR-B2.5 — RabbitMQ broker credentials ─────────────────────
# Broker admin (the Bitnami auth.username, default 'audittrace') +
# the separate scoped 'content-control' user the AMQP topology
# bootstrap Job provisions. Erlang cookie is the cluster shared
# secret — required when clustering.enabled=true (Profile B/C); a
# placeholder value is acceptable for single-node Profile A.
seed_kv rabbitmq/admin \
  username=rabbitmq_user.txt \
  password=rabbitmq_password.txt \
  erlang_cookie=rabbitmq_erlang_cookie.txt
seed_kv content-control/rabbitmq \
  username=rabbitmq_content_control_user.txt \
  password=rabbitmq_content_control_password.txt

# ─── Bitnami Redis password sync (closes 2026-05-04 drift class) ─────
# The Bitnami Redis subchart auto-generates the password into the k8s
# secret '${RELEASE}-redis' on first install. The seed_kv call above
# seeds Vault from secrets/redis_password.txt — a DIFFERENT value,
# which Bitnami never sees. Memory-server (vault.enabled=true) reads
# Vault → can't auth. Manual ``vault kv put`` aligned them on
# 2026-05-04 during the v1.0.9 ADR-046 live test; this block makes
# the alignment automatic on every ``make k8s-bootstrap-secrets`` run.
#
# Vault becomes a follower of the k8s secret rather than the leader.
# Swapping that around is a chart-level change tracked as a future
# follow-up (use ``redis.auth.existingSecret`` populated by a
# pre-install Vault Agent template). post-deploy-verify check 10/10
# asserts the two stay aligned.
echo "▶ Syncing Bitnami-generated Redis password → Vault..."
RPW_FROM_K8S=$(kubectl -n "${NAMESPACE}" get secret "${RELEASE}-redis" \
                 -o jsonpath='{.data.redis-password}' 2>/dev/null \
               | base64 -d 2>/dev/null || echo "")
if [[ -n "${RPW_FROM_K8S}" ]]; then
  printf '%s' "${RPW_FROM_K8S}" | kv_json_from_stdin password \
    | vault_exec_stdin kv put "${KV_MOUNT}/audittrace/redis/main" - >/dev/null
  echo "  ✓ ${KV_MOUNT}/audittrace/redis/main aligned to k8s secret '${RELEASE}-redis'"
  # Content-control does NOT need Redis access (ADR-048 broker
  # decision: RabbitMQ in PR-B2.5 / ADR-057). No content-control/redis
  # alignment performed.
else
  echo "  ⊝ k8s secret '${RELEASE}-redis' not found — skipping (chart not installed yet?)"
fi
# Keycloak admin pw is NOT seeded from secrets/ — it must be supplied
# directly via `vault kv put kv/audittrace/keycloak/admin password=...`
# by the operator after this script runs. See runbook 02-vault-unseal.md
# for the rotation procedure.
echo "  ⊝ keycloak/admin — operator must seed manually (see runbook)"

# M3-WU-3b (D4) — same posture as keycloak/admin above: the BFF's RFC 8693
# token-exchange confidential-client secret is Keycloak-GENERATED at realm
# import (audittrace-librechat-bff has no static `secret` field in
# realm-audittrace.json), so there is no secrets/*.txt seed file for it.
echo "  ⊝ librechat/bff-secret — operator must seed manually (see deploy runbook)"

echo ""
echo "✅ Vault configuration complete."
echo ""
echo "Next steps (a secret is never typed on a command line: \`key=-\` makes"
echo "vault read the value from stdin; paste it, then press Ctrl-D, or pipe it"
echo "from a 0600 file):"
echo "  1. Set Keycloak admin password:"
echo "     vault kv put ${KV_MOUNT}/audittrace/keycloak/admin password=-"
echo "  2. If console.enabled=true: set the LibreChat BFF's exchange secret"
echo "     (retrieve via kcadm from the running audittrace-librechat-bff"
echo "     client — see the deploy runbook):"
echo "     vault kv put ${KV_MOUNT}/audittrace/librechat/bff-secret secret=-"
echo "  3. helm upgrade --set vault.enabled=true to engage Vault Agent"
echo "     annotations on workloads."
echo "  4. Rotate VAULT_TOKEN: revoke the root token and use a less-"
echo "     privileged operator token going forward."
