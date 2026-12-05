#!/usr/bin/env bash
# Pre-deploy gate — run BEFORE any `helm install` / `helm upgrade` /
# `make k8s-rolling-image`. Exits non-zero if any check fails so the
# deploy aborts cleanly instead of producing CrashLoopBackOff pods.
#
# **Process discipline:** Always go through `make k8s-rolling-image
# TAG=v1.0.X` (or `make k8s-upgrade`) — never raw `helm upgrade`.
# Raw helm bypasses this preflight, which has cost time multiple
# times (2026-05-03, 2026-05-09 PR3/PR4 deploys hitting Vault-injector
# races recoverable only via kubectl-delete-pod cycles).
#
# Checks (in order, fail-fast):
#   1. `helm lint`              — chart syntax / values shape
#   2. `helm template`          — every manifest renders to valid YAML
#   3. `kubectl apply --dry-run=server` on the rendered manifests —
#      surfaces admission-controller errors (RBAC, schema, mutating
#      webhook failures) that pure-static checks miss
#   4. `scripts/check-vault-injector.sh` — synthetic-pod probe against
#      the Vault Agent injector. **This is the gate that would have
#      caught the 2026-05-03 TLS-handshake incident.**
#   5. `scripts/check-istiod-readiness.sh` — probes istiod's
#      Ready endpoints + control-plane deployment health. Catches
#      the 2026-05-04 incident class (CA service degraded → new pods
#      can't bootstrap SPIFFE identity, recover via k3s restart).
#   6. `scripts/check-anti-affinity-deadlock.sh` — renders the chart,
#      compares strict `requiredDuringSchedulingIgnoredDuringExecution`
#      podAntiAffinity replicaCount against actual node count. Catches
#      the chart-change-deadlock class on single-node clusters.
#
# Skips:
#   - Bitnami subchart manifests (postgresql, redis): the chart pulls them
#     in by reference and `kubectl apply --dry-run=server` would also test
#     them, but they're managed upstream — failures there are not actionable
#     by this PR. We still lint them (helm-lint check) but don't dry-run.
#
# Values files (the deploy's own configuration):
#   By default the checks render with the placeholder --set list below, which is a
#   DIFFERENT configuration from any real deploy. Pass the deploy's values files
#   to validate the configuration that will actually be installed:
#     scripts/deploy-preflight.sh -f base.yaml -f overlay.yaml
#     PREFLIGHT_VALUES="base.yaml overlay.yaml" scripts/deploy-preflight.sh
#   (both forms accepted; env files first, then -f files, in order; the env form is
#   whitespace-separated, so a path with a space needs -f). Every file must exist
#   (exit 2, naming it). When any file is given the placeholder --set list is NOT
#   applied; the same files go to helm lint, helm template and the anti-affinity
#   probe. With no file the behaviour is unchanged.
#
# Modes (#492). The strict mode above is the default and what the cloud lane uses: the
# files ARE the configuration, so a render that lacks a required secret is refused.
# A release that keeps its secrets and hosts as STORED Helm values (the runner upgrades
# with --reset-then-reuse-values) has none of them in its files, so the runner selects
#   PREFLIGHT_BASE=placeholders
# which writes the placeholder set below as a generated values file placed FIRST (the
# lowest precedence), then the deploy's files, then the TAG. The placeholders are never
# --set (that would outrank the files). The file lives in a mktemp dir removed on exit.
# Any other PREFLIGHT_BASE value is refused (exit 2). The log states the mode that ran.
#
# Exit codes:
#   0 — all checks passed
#   1 — environment problem (no helm, no kubectl, cluster unreachable)
#   2 — chart problem (lint / template / apply rejected)
#   3 — injector problem (Vault Agent webhook unhealthy)
#   4 — istiod degraded (control-plane Ready < desired, no endpoints,
#       or /ready probe failing)
#   5 — anti-affinity deadlock detected (replicaCount > nodeCount with
#       strict podAntiAffinity)

set -euo pipefail

CHART_DIR="${CHART_DIR:-charts/audittrace}"
NAMESPACE="${NAMESPACE:-audittrace}"
RELEASE="${RELEASE:-audittrace}"
EXPLICIT_TAG="${TAG:-}"
TAG="${TAG:-latest}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Scratch files (rendered chart, lint/dry-run output). /tmp unless overridden.
PREFLIGHT_TMPDIR="${PREFLIGHT_TMPDIR:-/tmp}"

# ── values files: PREFLIGHT_VALUES (space-separated) then repeated -f <file> ──
VALUES_FILES=()
if [ -n "${PREFLIGHT_VALUES:-}" ]; then
    read -r -a _env_values <<<"$PREFLIGHT_VALUES"
    VALUES_FILES+=("${_env_values[@]}")
fi
while [ $# -gt 0 ]; do
    case "$1" in
        -f)
            if [ $# -lt 2 ]; then
                echo "[preflight] ERROR: -f needs a values file argument (exit 2)" >&2
                exit 2
            fi
            VALUES_FILES+=("$2")
            shift 2
            ;;
        *)
            echo "[preflight] ERROR: unknown argument '$1' (exit 2); usage: deploy-preflight.sh [-f values.yaml]..." >&2
            exit 2
            ;;
    esac
done
VALUES_ARGS=()
for _vf in ${VALUES_FILES[@]+"${VALUES_FILES[@]}"}; do
    if [ ! -f "$_vf" ]; then
        echo "[preflight] ERROR: values file not found: $_vf (exit 2)" >&2
        exit 2
    fi
    VALUES_ARGS+=(-f "$_vf")
done

PREFLIGHT_MODE="strict"
case "${PREFLIGHT_BASE:-}" in
    "") ;;
    placeholders) PREFLIGHT_MODE="placeholder-base" ;;
    *)
        echo "[preflight] ERROR: unknown PREFLIGHT_BASE '${PREFLIGHT_BASE}' (exit 2); only 'placeholders' is accepted" >&2
        exit 2
        ;;
esac

if [ "$PREFLIGHT_MODE" = "placeholder-base" ]; then
    # Written once, removed on every exit path (success, refusal, set -e failure).
    BASE_DIR="$(mktemp -d "$PREFLIGHT_TMPDIR/preflight-base.XXXXXX")"
    trap 'rm -rf "$BASE_DIR"' EXIT
    BASE_FILE="$BASE_DIR/placeholders.yaml"
    # Keep in step with PLACEHOLDER_SETS below (tests compare the two key sets).
    cat > "$BASE_FILE" <<'YAML'
vault:
  enabled: true
secrets:
  minio:
    secretKey: preflight
    kmsKey: preflight
  chromadb:
    token: preflight
  keycloak:
    adminPassword: preflight
  postgres:
    appPassword: preflight
    password: preflight
  redis:
    password: preflight
  summariser:
    password: preflight
externalLLM:
  host: preflight.invalid
observability:
  external:
    langfuseHost: preflight.invalid
    tempoHost: preflight.invalid
    lokiHost: preflight.invalid
YAML
    # FIRST: lowest precedence; every deploy file (and the tag) lands on top.
    VALUES_FILES=("$BASE_FILE" ${VALUES_FILES[@]+"${VALUES_FILES[@]}"})
    VALUES_ARGS=(-f "$BASE_FILE" ${VALUES_ARGS[@]+"${VALUES_ARGS[@]}"})
fi

if [ "${#VALUES_ARGS[@]}" -gt 0 ]; then
    # The deploy's own configuration: no placeholders.
    LINT_SETS=()
    TEMPLATE_SETS=()
    # The deploy sets memoryServer.image.tag on top of the overlays (runner P2), so
    # an explicit TAG (the runner always sets one; `make deploy-preflight TAG=x`)
    # is applied after them: honoured, never ignored. Unset or empty: the files own it.
    if [ -n "$EXPLICIT_TAG" ]; then
        TEMPLATE_SETS=(--set memoryServer.image.tag="$EXPLICIT_TAG")
    fi
else
    PLACEHOLDER_SETS=(
        --set vault.enabled=true --set secrets.minio.secretKey=preflight
        --set secrets.minio.kmsKey=preflight
        --set secrets.chromadb.token=preflight --set secrets.keycloak.adminPassword=preflight
        --set secrets.postgres.appPassword=preflight --set secrets.postgres.password=preflight
        --set secrets.redis.password=preflight --set secrets.summariser.password=preflight
        --set externalLLM.host=preflight.invalid
        --set observability.external.langfuseHost=preflight.invalid
        --set observability.external.tempoHost=preflight.invalid
        --set observability.external.lokiHost=preflight.invalid
    )
    LINT_SETS=("${PLACEHOLDER_SETS[@]}")
    TEMPLATE_SETS=("${PLACEHOLDER_SETS[@]}" --set memoryServer.image.tag="$TAG")
fi

echo "[preflight] === audittrace deploy pre-flight ==="
echo "[preflight] chart=$CHART_DIR namespace=$NAMESPACE release=$RELEASE tag=$TAG"
echo "[preflight] mode=$PREFLIGHT_MODE"
if [ "$PREFLIGHT_MODE" = "placeholder-base" ]; then
    echo "[preflight] values files (lowest precedence first): ${VALUES_FILES[*]} (placeholders are the base file; tag set last)"
elif [ "${#VALUES_ARGS[@]}" -gt 0 ]; then
    echo "[preflight] values files: ${VALUES_FILES[*]} (placeholder --set list not applied)"
fi

# ── 0. environment ──────────────────────────────────────────────────────────
for tool in helm kubectl; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "[preflight] ERROR: $tool not on PATH (exit 1)" >&2
        exit 1
    fi
done

# ── 1. helm lint ────────────────────────────────────────────────────────────
echo "[preflight] (1/6) helm lint ..."
if ! helm lint "$CHART_DIR" ${VALUES_ARGS[@]+"${VALUES_ARGS[@]}"} ${LINT_SETS[@]+"${LINT_SETS[@]}"} \
        > "$PREFLIGHT_TMPDIR/audittrace-helm-lint.out" 2>&1; then
    echo "[preflight] ERROR: helm lint failed (exit 2)" >&2
    cat "$PREFLIGHT_TMPDIR/audittrace-helm-lint.out" >&2
    exit 2
fi
echo "[preflight] (1/6) helm lint OK"

# ── 2. helm template ────────────────────────────────────────────────────────
echo "[preflight] (2/6) helm template ..."
if ! helm template "$RELEASE" "$CHART_DIR" -n "$NAMESPACE" \
        ${VALUES_ARGS[@]+"${VALUES_ARGS[@]}"} ${TEMPLATE_SETS[@]+"${TEMPLATE_SETS[@]}"} \
        > "$PREFLIGHT_TMPDIR/audittrace-helm-rendered.yaml" 2>"$PREFLIGHT_TMPDIR/audittrace-helm-template.err"; then
    echo "[preflight] ERROR: helm template failed (exit 2)" >&2
    cat "$PREFLIGHT_TMPDIR/audittrace-helm-template.err" >&2
    exit 2
fi
echo "[preflight] (2/6) helm template OK ($(wc -l < "$PREFLIGHT_TMPDIR/audittrace-helm-rendered.yaml") lines rendered)"

# ── 3. kubectl apply --dry-run=server ───────────────────────────────────────
KUBECONFIG_FLAG=""
if [ -n "${KUBECONFIG:-}" ]; then
    KUBECONFIG_FLAG="--kubeconfig=$KUBECONFIG"
elif [ -f "$HOME/.kube/config" ]; then
    KUBECONFIG_FLAG="--kubeconfig=$HOME/.kube/config"
fi

echo "[preflight] (3/6) kubectl apply --dry-run=server ..."
if ! kubectl $KUBECONFIG_FLAG -n "$NAMESPACE" get pods >/dev/null 2>&1; then
    echo "[preflight] WARN: cluster unreachable — skipping dry-run-server" >&2
    echo "[preflight]       (set KUBECONFIG to enable; this gate becomes" >&2
    echo "[preflight]        no-op in CI without cluster access)" >&2
else
    # No `-n NAMESPACE` flag: the chart includes manifests targeting other
    # namespaces (e.g. istio-system Gateway, default RBAC). Each manifest's
    # own `metadata.namespace` is honoured when no flag is set.
    set +e
    kubectl $KUBECONFIG_FLAG apply --dry-run=server \
            -f "$PREFLIGHT_TMPDIR/audittrace-helm-rendered.yaml" \
            > "$PREFLIGHT_TMPDIR/audittrace-dryrun.out" 2>&1
    rc=$?
    set -e

    # Filter known-benign noise:
    #   - "Endpoints is deprecated" — k8s 1.33 deprecation warning
    # "provided port is already allocated" is NOT filtered: it is a real
    # error (a NodePort Service rendered without its namespace collides with
    # the one in the current context namespace), and hiding it let a chart
    # defect through. Each pattern kept below is covered by a test.
    # `|| true` — empty grep result is the SUCCESS case; without this,
    # `set -e` kills the script on the no-match exit.
    real_errors=$(grep -E "^(error|Error|invalid|Invalid)" "$PREFLIGHT_TMPDIR/audittrace-dryrun.out" \
                  | grep -v "Endpoints is deprecated" \
                  | grep -v "missing the kubectl.kubernetes.io/last-applied-configuration" \
                  || true)
    if [ -n "$real_errors" ]; then
        echo "[preflight] ERROR: kubectl apply --dry-run=server failed (exit 2)" >&2
        echo "$real_errors" >&2
        exit 2
    fi
    if [ "$rc" -ne 0 ]; then
        # Non-zero exit but no "real" errors after filtering — log a note
        # so it doesn't go silently.
        echo "[preflight] (3/6) kubectl dry-run reported non-zero (rc=$rc) but" \
             "only known-benign messages — proceeding."
    else
        echo "[preflight] (3/6) kubectl apply --dry-run=server OK"
    fi
fi

# ── 4. Vault Agent injector probe ──────────────────────────────────────────
# Only relevant if the deploy will use vault.enabled=true (the prod path).
echo "[preflight] (4/6) vault-injector probe ..."
if [ -x "$SCRIPT_DIR/check-vault-injector.sh" ]; then
    # `cmd; rc=$?; if …` instead of `if ! cmd; then rc=$?` — inside an
    # `if !` body `$?` is the negated result (always 0), so the old form
    # always took the ERROR branch even when the probe meant SKIP. Plain
    # capture preserves the probe's actual exit code (1 = skip, ≥2 = fail).
    set +e
    NAMESPACE="$NAMESPACE" "$SCRIPT_DIR/check-vault-injector.sh"
    rc=$?
    set -e
    if [ "$rc" -eq 0 ]; then
        echo "[preflight] (4/6) vault-injector probe OK"
    elif [ "$rc" -eq 1 ]; then
        echo "[preflight] WARN: vault-injector probe could not run (cluster unreachable)" >&2
        echo "[preflight]       — skipping. CI without cluster will hit this branch." >&2
    else
        echo "[preflight] ERROR: vault-injector probe FAILED (exit 3)" >&2
        echo "[preflight]        DO NOT proceed with deploy — pods would crash." >&2
        exit 3
    fi
else
    echo "[preflight] WARN: $SCRIPT_DIR/check-vault-injector.sh not executable" >&2
fi

# ── 5. istiod readiness probe ──────────────────────────────────────────────
# Catches the 2026-05-04 incident class: istiod's CA service in a
# degraded state, new pods admit with sidecar but never reach Ready
# because the SPIFFE bootstrap fails. Recovery is k3s restart; cost
# 30+ min per incident if not caught pre-deploy.
echo "[preflight] (5/6) istiod readiness probe ..."
if [ -x "$SCRIPT_DIR/check-istiod-readiness.sh" ]; then
    set +e
    "$SCRIPT_DIR/check-istiod-readiness.sh"
    rc=$?
    set -e
    if [ "$rc" -eq 0 ]; then
        echo "[preflight] (5/6) istiod probe OK"
    elif [ "$rc" -eq 1 ]; then
        echo "[preflight] WARN: istiod probe could not run (no cluster / no Istio)" >&2
        echo "[preflight]       — skipping." >&2
    else
        echo "[preflight] ERROR: istiod probe FAILED (exit 4)" >&2
        echo "[preflight]        DO NOT proceed — workload identity would fail to bootstrap." >&2
        exit 4
    fi
fi

# ── 6. Anti-affinity deadlock probe ────────────────────────────────────────
# Catches: chart change introduces strict podAntiAffinity with
# replicaCount > nodeCount; deploy hangs in Pending forever. Single-
# node clusters (laptop dev, k3s) are most exposed; production clusters
# generally have nodeCount > replicaCount but the gate is universal.
echo "[preflight] (6/6) anti-affinity deadlock probe ..."
if [ -x "$SCRIPT_DIR/check-anti-affinity-deadlock.sh" ]; then
    set +e
    # With the deploy's own values files the probe renders those; with none it
    # keeps rendering the laptop values file as before.
    CHART_DIR="$CHART_DIR" RELEASE="$RELEASE" NAMESPACE="$NAMESPACE" \
        VALUES_FILE="$CHART_DIR/values-local.yaml" \
        VALUES_FILES="${VALUES_FILES[*]-}" \
        "$SCRIPT_DIR/check-anti-affinity-deadlock.sh"
    rc=$?
    set -e
    if [ "$rc" -eq 0 ]; then
        echo "[preflight] (6/6) anti-affinity probe OK"
    elif [ "$rc" -eq 1 ]; then
        echo "[preflight] WARN: anti-affinity probe could not run; skipping." >&2
    else
        echo "[preflight] ERROR: anti-affinity deadlock detected (exit 5)" >&2
        echo "[preflight]        DO NOT proceed — pods would hang in Pending." >&2
        exit 5
    fi
fi

echo "[preflight] === all checks passed — safe to proceed with deploy ==="
exit 0
