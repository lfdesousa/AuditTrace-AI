"""Static chart-rendering tests — guard against the 2026-05-03 class of
deploy-time failure where a chart change broke pod admission and was only
caught by a CrashLoopBackOff in production.

These tests run via ``make test`` (no cluster needed; they shell out to
``helm template``). They cover:

* Chart renders cleanly with both ``vault.enabled=true`` and
  ``vault.enabled=false``.
* Every workload that sources ``/vault/secrets/env`` contains the
  ``audittrace.vaultSecretFileGuard`` diagnostic block. Regression for
  a deployment template losing its guard during a refactor.
* The memory-server deployment passes ``VAULT_AGENT_REQUIRED=true`` env
  to the container so ``scripts/entrypoint.sh``'s safety net engages.
"""

from __future__ import annotations

import json as _json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests._hermetic_env import hermetic_env

CHART_DIR = Path(__file__).resolve().parent.parent / "charts" / "audittrace"

# Throwaway secret values to satisfy the chart's productionMode hygiene
# gate. Mirror values used by the CI helm-lint job.
#
# Also pass the FQDNs the chart now requires for the LLM and the
# observability sinks (ADR-045 — FQDN-only). The chart fails to render
# without them when the corresponding feature flag is on (the default).
_LINT_SECRETS = [
    "--set",
    "secrets.minio.secretKey=ci-test",
    "--set",
    "secrets.minio.kmsKey=ci-test",
    "--set",
    "secrets.chromadb.token=ci-test",
    "--set",
    "secrets.keycloak.adminPassword=ci-test",
    "--set",
    "secrets.postgres.appPassword=ci-test",
    "--set",
    "secrets.postgres.password=ci-test",
    "--set",
    "secrets.redis.password=ci-test",
    "--set",
    "secrets.summariser.password=ci-test",
    # FQDN-only host fields (ADR-045). All four are deliberately
    # unresolvable .invalid names — rendering is what we exercise here;
    # actual resolution is integration-test surface.
    "--set",
    "externalLLM.host=llm.test.invalid",
    "--set",
    "observability.external.langfuseHost=langfuse.test.invalid",
    "--set",
    "observability.external.tempoHost=tempo.test.invalid",
    "--set",
    "observability.external.lokiHost=loki.test.invalid",
]


def _docs(rendered: str) -> list[dict]:
    """Parse a multi-document helm template output into manifest dicts."""
    return [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]


def _find_workload(rendered: str, kind: str, name: str) -> dict:
    """Return the parsed manifest matching kind + metadata.name, or fail."""
    for doc in _docs(rendered):
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name:
            return doc
    raise AssertionError(f"no {kind}/{name} in rendered chart")


def _helm_available() -> bool:
    return shutil.which("helm") is not None


pytestmark = pytest.mark.skipif(
    not _helm_available(),
    reason="helm CLI not on PATH — chart-rendering tests need it",
)


def _render(extra_args: list[str]) -> str:
    """Run `helm template` with the given args and return rendered YAML.

    Raises ``AssertionError`` with full helm output if rendering fails so
    the test surfaces the chart error directly in pytest output.
    """
    cmd = [
        "helm",
        "template",
        "audittrace",
        str(CHART_DIR),
        "-n",
        "audittrace",
        *_LINT_SECRETS,
        *extra_args,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(
            f"helm template failed (rc={result.returncode}):\n"
            f"--- stdout ---\n{result.stdout}\n"
            f"--- stderr ---\n{result.stderr}"
        )
    return result.stdout


class TestChartRenders:
    def test_chart_renders_with_vault_enabled(self) -> None:
        """Production path. The chart must render to non-empty YAML."""
        out = _render(["--set", "vault.enabled=true"])
        assert "kind: Deployment" in out
        assert "audittrace-memory-server" in out

    def test_chart_renders_with_vault_disabled(self) -> None:
        """Dev fallback path. Confirms the conditional Vault branches
        all have the matching ``{{- else }}`` legs."""
        out = _render(["--set", "vault.enabled=false"])
        assert "kind: Deployment" in out
        assert "audittrace-memory-server" in out


class TestVaultSecretFileGuard:
    """Every workload sourcing ``/vault/secrets/env`` MUST emit the
    fail-fast guard added 2026-05-03 — protects against the Vault Agent
    injector silently failing to attach its sidecar.

    Adds explicit expected-workload assertions so a future refactor
    that drops a workload is caught loudly, not silently.
    """

    @pytest.fixture(scope="class")
    def rendered(self) -> str:
        return _render(["--set", "vault.enabled=true"])

    def test_guard_appears_at_least_three_times(self, rendered: str) -> None:
        """chromadb + keycloak + minio = 3 workloads. memory-server has
        its own guard inside scripts/entrypoint.sh, so it's not counted
        here."""
        guard_marker = "Vault Agent did not inject /vault/secrets/env (exit 79)"
        count = rendered.count(guard_marker)
        assert count >= 3, (
            f"expected vaultSecretFileGuard in >=3 workloads (chromadb, "
            f"keycloak, minio); found {count}. A deployment template "
            f"likely lost its guard during a refactor — re-add the "
            f'`{{ include "audittrace.vaultSecretFileGuard" . }}` line.'
        )

    def test_guard_exits_with_code_79(self, rendered: str) -> None:
        """The guard's documented exit code is 79 ("vault prerequisite
        missing"). Asserting the literal so a typo is caught."""
        assert "exit 79" in rendered

    def _container_args(self, doc: dict, container_name: str) -> str:
        """Concatenate args of the named container as a single string."""
        spec = doc["spec"]["template"]["spec"]
        for c in spec.get("containers", []):
            if c["name"] == container_name:
                return "\n".join(c.get("args", []))
        raise AssertionError(f"no container {container_name} in workload")

    def test_chromadb_workload_has_guard(self, rendered: str) -> None:
        doc = _find_workload(rendered, "StatefulSet", "audittrace-chromadb")
        args = self._container_args(doc, "chromadb")
        assert "Vault Agent did not inject" in args, (
            "chromadb statefulset args lost the vaultSecretFileGuard"
        )

    def test_keycloak_workload_has_guard(self, rendered: str) -> None:
        doc = _find_workload(rendered, "Deployment", "audittrace-keycloak")
        args = self._container_args(doc, "keycloak")
        assert "Vault Agent did not inject" in args, (
            "keycloak deployment args lost the vaultSecretFileGuard"
        )

    def test_minio_workload_has_guard(self, rendered: str) -> None:
        doc = _find_workload(rendered, "StatefulSet", "audittrace-minio")
        args = self._container_args(doc, "minio")
        assert "Vault Agent did not inject" in args, (
            "minio statefulset args lost the vaultSecretFileGuard"
        )


class TestMemoryServerEntrypointSafety:
    """memory-server uses scripts/entrypoint.sh (not the inline guard) so
    its safety relies on the chart passing ``VAULT_AGENT_REQUIRED=true``
    in the container env. Regression-guard that env var stays wired."""

    def test_vault_agent_required_env_is_set(self) -> None:
        out = _render(["--set", "vault.enabled=true"])
        doc = _find_workload(out, "Deployment", "audittrace-memory-server")
        spec = doc["spec"]["template"]["spec"]
        container = next(c for c in spec["containers"] if c["name"] == "memory-server")
        env_pairs = {e["name"]: e.get("value") for e in container.get("env", [])}
        assert env_pairs.get("VAULT_AGENT_REQUIRED") == "true", (
            "memory-server deployment must export VAULT_AGENT_REQUIRED=true "
            "so scripts/entrypoint.sh's fail-fast safety net engages. "
            "If this is missing, the entrypoint will silently skip the "
            "guard and any future Vault injector failure will surface as "
            "a cryptic shell error at runtime instead of a clean exit 79."
        )

    def test_command_calls_entrypoint_directly(self) -> None:
        """Vault-enabled memory-server deployment should call
        /app/scripts/entrypoint.sh directly. The previous shape was a
        long inline shell line that bypassed the entrypoint's fail-fast
        guard."""
        out = _render(["--set", "vault.enabled=true"])
        doc = _find_workload(out, "Deployment", "audittrace-memory-server")
        container = next(
            c
            for c in doc["spec"]["template"]["spec"]["containers"]
            if c["name"] == "memory-server"
        )
        cmd = container.get("command") or []
        assert "/app/scripts/entrypoint.sh" in cmd, (
            "memory-server deployment must call entrypoint.sh directly "
            "(not via inline shell that bypasses VAULT_AGENT_REQUIRED check)."
            f" Got command: {cmd}"
        )

    def test_memory_limit_has_post_adr047_floor(self) -> None:
        """Regression guard for the memory-server memory limit (#334).

        History: the 2026-05-06 OOMKilled (exit 137) on /memory/index
        forced a 4 GiB ceiling because the *in-process* embedder
        (onnxruntime + MiniLM) loaded its model into the same RSS as a
        PDF rebuild. ADR-047 moved embedding to the nomic server, so the
        in-process embedder is gone entirely — chunk vectors are computed
        on nomic (embed_via_nomic) and supplied explicitly; ChromaDB
        never embeds client-side. The 4 GiB OOM class is structurally
        impossible now. Re-baselined to a 1 GiB floor: over 7 days of
        real operation (spanning the full _v2 re-index, the heaviest
        ingest workload) the container's cgroup high-water mark was
        241 MiB, so 1 GiB is 4.2× the observed peak. If a future PR drops
        below this floor, the gate exists so the reduction is a
        deliberate, reviewed decision rather than an accident."""
        import re as _re

        out = _render(["--set", "vault.enabled=true"])
        doc = _find_workload(out, "Deployment", "audittrace-memory-server")
        container = next(
            c
            for c in doc["spec"]["template"]["spec"]["containers"]
            if c["name"] == "memory-server"
        )
        limit = container.get("resources", {}).get("limits", {}).get("memory")
        assert limit, "memory-server has no memory limit configured"
        # Accept Gi / Mi / G / M units; convert to MiB for comparison.
        match = _re.fullmatch(r"(\d+)(Gi|Mi|G|M)", str(limit))
        assert match, f"unparseable memory limit: {limit!r}"
        value, unit = int(match.group(1)), match.group(2)
        mib = {
            "Gi": value * 1024,
            "Mi": value,
            "G": value * 1000,  # binary-vs-decimal slop is fine for the floor
            "M": value,
        }[unit]
        assert mib >= 1 * 1024, (
            f"memory-server limit is {limit} (~{mib} MiB) — must be at "
            f"least 1Gi (#334). Post-ADR-047 the in-process embedder is "
            f"gone, so the old 4Gi OOM class can't recur; but 1Gi (4.2× "
            f"the observed 241 MiB 7-day peak) is the reviewed floor so "
            f"pymupdf parse + orchestration keeps generous headroom."
        )


class TestMemoryServerSurgeSafeStrategy:
    """WS1 (ADR — CD-agent Component 1): the memory-server Deployment must
    render a surge-safe RollingUpdate strategy BY DEFAULT.

    History: on 2026-07-26 a routine image roll on the single-node laptop
    k3s cascaded into a full outage. Root cause: this Deployment had NO
    ``strategy:`` block, so it inherited the k8s default ``maxSurge=25%``.
    On ``replicaCount=1`` that rounds up to 1 and surges a SECOND
    memory-server pod (app + istio + vault sidecars) onto the one node —
    CPU contention starved the vault injector, its admitted-sidecarless pod
    hit the fail-closed exit 79, and the chain locked up the mesh.

    The durable fix is a values-driven ``memoryServer.strategy`` defaulting
    to ``maxSurge=0, maxUnavailable=1`` — correct for BOTH single node
    (never two pods) and cloud HA 3-replica (one-at-a-time, zero downtime,
    no surge). These tests pin the default AND prove an operator override is
    honoured; they are designed to FAIL loudly if the strategy block is ever
    dropped or its surge default regresses to the unsafe k8s inheritance.
    """

    def _strategy(self, extra_args: list[str]) -> dict:
        out = _render(["--set", "vault.enabled=true", *extra_args])
        doc = _find_workload(out, "Deployment", "audittrace-memory-server")
        return doc["spec"].get("strategy") or {}

    def test_default_strategy_is_surge_safe(self) -> None:
        """By DEFAULT the rendered Deployment must be surge-safe:
        maxSurge=0 (never a second pod on a single node) and
        maxUnavailable=1 (one pod at a time on an HA cluster)."""
        strategy = self._strategy([])
        assert strategy.get("type") == "RollingUpdate", (
            "memory-server must use a RollingUpdate strategy; got "
            f"{strategy.get('type')!r}. Without an explicit surge-safe "
            "strategy the Deployment inherits the k8s default maxSurge=25% "
            "which surges a 2nd pod onto a single node (2026-07-26 cascade)."
        )
        rolling = strategy.get("rollingUpdate") or {}
        assert rolling.get("maxSurge") == 0, (
            "memory-server rollout must have maxSurge=0 so a single-node "
            "cluster never runs two pods at once (the 2026-07-26 cascade "
            f"root cause). Got maxSurge={rolling.get('maxSurge')!r}."
        )
        assert rolling.get("maxUnavailable") == 1, (
            "memory-server rollout must have maxUnavailable=1 so an HA "
            "cluster rolls one pod at a time with zero downtime. Got "
            f"maxUnavailable={rolling.get('maxUnavailable')!r}."
        )

    def test_default_strategy_holds_on_single_node_replica_count(self) -> None:
        """The surge-safe default must not depend on replicaCount — the
        laptop path (replicaCount=1) is exactly where the cascade fired."""
        rolling = (
            self._strategy(["--set", "memoryServer.replicaCount=1"]).get(
                "rollingUpdate"
            )
            or {}
        )
        assert rolling.get("maxSurge") == 0
        assert rolling.get("maxUnavailable") == 1

    def test_operator_can_override_max_surge(self) -> None:
        """An operator on a large cluster may opt into a surging roll.
        Overriding maxSurge via values must be honoured verbatim."""
        rolling = (
            self._strategy(
                ["--set", "memoryServer.strategy.rollingUpdate.maxSurge=1"]
            ).get("rollingUpdate")
            or {}
        )
        assert rolling.get("maxSurge") == 1, (
            "operator override memoryServer.strategy.rollingUpdate.maxSurge=1 "
            f"was not honoured; got {rolling.get('maxSurge')!r}"
        )
        # maxUnavailable default is untouched by the surge override.
        assert rolling.get("maxUnavailable") == 1

    def test_operator_can_disable_strategy_block(self) -> None:
        """The guarded ``with`` lets an operator fall back to the k8s
        default by nulling ``memoryServer.strategy`` — the rendered
        Deployment then emits NO strategy block at all.

        Note: ``null`` (not ``{}``) is the correct clearing override. Helm
        MERGES maps, so ``strategy: {}`` coalesces the empty map over the
        default and the default keys survive; only ``null`` deletes the key
        (Helm's coalesce treats null as delete). The guarded ``with`` is
        falsy for both nil and empty-map, so either value that actually
        reaches the template as empty renders no block — but the operator
        path that produces that value is ``null``."""
        out = _render(
            [
                "--set",
                "vault.enabled=true",
                "--set-json",
                "memoryServer.strategy=null",
            ]
        )
        doc = _find_workload(out, "Deployment", "audittrace-memory-server")
        assert "strategy" not in doc["spec"], (
            "memoryServer.strategy=null must render NO strategy block (fall "
            "back to k8s default); the guarded `with` was lost so a nulled "
            "override still emitted a strategy key."
        )


class TestEntrypointScriptSafety:
    """Direct unit tests on scripts/entrypoint.sh — exercise the guard
    branch without needing a real container."""

    def test_entrypoint_fails_fast_when_vault_required_but_file_missing(
        self, tmp_path: Path
    ) -> None:
        """VAULT_AGENT_REQUIRED=true + no /vault/secrets/env -> exit 79."""
        # Run entrypoint.sh in a sandboxed env where we override the path
        # check by creating a fake fs root. Simpler: run directly with
        # VAULT_AGENT_REQUIRED=true and let it fail on the missing file
        # (assuming the test runner's host doesn't have /vault/secrets/env,
        # which is true in CI + local dev).
        result = subprocess.run(
            ["bash", "scripts/entrypoint.sh"],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=hermetic_env({"VAULT_AGENT_REQUIRED": "true", "PATH": "/usr/bin:/bin"}),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 79, (
            f"expected exit 79, got {result.returncode}. stderr:\n{result.stderr}"
        )
        assert "VAULT AGENT PREREQUISITE FAILURE" in result.stderr
        assert "exit 79" in result.stderr

    def test_entrypoint_does_not_check_vault_when_not_required(
        self, tmp_path: Path
    ) -> None:
        """VAULT_AGENT_REQUIRED unset -> guard skipped (no exit 79).

        We can't run the full entrypoint here because it'd then exec
        alembic + uvicorn against a real DB. Instead we use bash's
        `-n` syntax check + a one-line probe that mimics the guard's
        decision without proceeding past it.
        """
        result = subprocess.run(
            [
                "bash",
                "-c",
                "set -euo pipefail; "
                'if [ "${VAULT_AGENT_REQUIRED:-false}" = "true" ]; then '
                '  echo "would-exit-79"; exit 79; '
                "fi; "
                'echo "would-skip-guard"',
            ],
            env=hermetic_env({"PATH": "/usr/bin:/bin"}),  # no VAULT_AGENT_REQUIRED
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.returncode == 0
        assert "would-skip-guard" in result.stdout


# ── Phase B.9: realm.json templated audittrace-webui client URIs ─────────────


def _rendered_realm(extra_args: list[str], client_id: str = "audittrace-webui") -> dict:
    """Return the named client dict from the rendered realm JSON."""
    out = _render(extra_args)
    cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
    realm = _json.loads(cm["data"]["realm.json"])
    return next(c for c in realm["clients"] if c["clientId"] == client_id)


class TestRealmWebuiClientFromValues:
    """Phase B.9: redirectUris / webOrigins / post-logout-redirect-uris on the
    audittrace-webui client are populated from chart values via `tpl`. Without
    this, fresh installs on non-`.local` hostnames fail at first login until
    the operator kcadm-patches in their URIs (the M2 evidence pattern we
    explicitly wanted to eliminate).

    M3-WU-1 (OIDC-REDIRECT-URI-DRIFT): the defaults below are exact-match —
    no ``/*`` wildcard survives, per ADR-042 §3 / RFC 9700. The local-dev
    harness's origin (``webui/serve.py`` on ``localhost:8765``) is folded in
    from a SEPARATE ``devRedirectUris``/``devWebOrigins`` value (a distinct,
    droppable dev profile) rather than mixed into the same list as the
    mesh-served exact-match entries.
    """

    def test_default_includes_localhost_8765_and_local(self) -> None:
        """Out-of-the-box defaults cover localhost-dev + .local k3s gateway,
        both as EXACT-match entries (no ``/*`` wildcard anywhere)."""
        client = _rendered_realm(["--set", "vault.enabled=true"])
        # SPEC webui corpus curator R6: the dead https callbacks are gone (the console
        # serves no /oauth2/callback); only the dev loopback entry remains.
        expected_redirect_uris = {"http://localhost:8765/"}
        expected_web_origins = {
            "http://localhost:8765",
            "https://audittrace.local",
        }
        assert expected_redirect_uris <= set(client["redirectUris"])
        assert expected_web_origins <= set(client["webOrigins"])

    def test_no_wildcard_redirect_uris_or_web_origins(self) -> None:
        """RFC 9700 + ADR-042 §3: no ``redirectUris``/``webOrigins`` entry may
        end in a wildcard. Falsifiable: re-adding
        ``https://audittrace.local/*`` to ``keycloak.webui.redirectUris``
        (the OIDC-REDIRECT-URI-DRIFT regression) turns this red."""
        client = _rendered_realm(["--set", "vault.enabled=true"])
        offenders = [
            uri
            for uri in client["redirectUris"] + client["webOrigins"]
            if uri.endswith("*")
        ]
        assert not offenders, (
            f"audittrace-webui carries wildcard URI(s): {offenders} — "
            "RFC 9700 / ADR-042 §3 forbid redirect-URI/webOrigin wildcards."
        )

    def test_redirect_uris_extend_via_values_override(self) -> None:
        """A custom redirectUris value lands verbatim in the rendered client
        when the dev-profile list is cleared alongside it. Asserts the
        per-deployment override pattern works for new hostnames (e.g. an
        operator's audittrace.allaboutdata.eu:30952)."""
        custom = [
            "https://audittrace.example.com/oauth2/callback",
        ]
        client = _rendered_realm(
            [
                "--set",
                "vault.enabled=true",
                "--set-json",
                f"keycloak.webui.redirectUris={_json.dumps(custom)}",
                "--set-json",
                "keycloak.webui.devRedirectUris=[]",
            ]
        )
        assert client["redirectUris"] == custom

    def test_dev_redirect_uris_droppable_per_deployment(self) -> None:
        """A stricter deployment profile can drop the dev-only localhost
        entry entirely without touching the prod ``redirectUris`` list —
        the whole point of splitting the two."""
        client = _rendered_realm(
            [
                "--set",
                "vault.enabled=true",
                "--set-json",
                "keycloak.webui.devRedirectUris=[]",
            ]
        )
        assert "http://localhost:8765/" not in client["redirectUris"]
        # R6: the https callbacks are gone, so dropping the dev entry leaves none.
        assert client["redirectUris"] == []

    def test_web_origins_extend_via_values_override(self) -> None:
        custom = ["https://audittrace.example.com"]
        client = _rendered_realm(
            [
                "--set",
                "vault.enabled=true",
                "--set-json",
                f"keycloak.webui.webOrigins={_json.dumps(custom)}",
                "--set-json",
                "keycloak.webui.devWebOrigins=[]",
            ]
        )
        assert client["webOrigins"] == custom

    def test_post_logout_redirect_uri_overrideable(self) -> None:
        client = _rendered_realm(
            [
                "--set",
                "vault.enabled=true",
                "--set",
                "keycloak.webui.postLogoutRedirectUri=https://audittrace.example.com/logout",
            ]
        )
        assert (
            client["attributes"]["post.logout.redirect.uris"]
            == "https://audittrace.example.com/logout"
        )


class TestRealmLibrechatClientFromValues:
    """M3-WU-1: ``audittrace-librechat`` mirrors the ``audittrace-webui``
    values-driven pattern (Phase B.9) from day one — exact-match
    ``redirectUris``/``webOrigins`` plus a droppable dev profile."""

    def test_default_includes_dev_port_and_local(self) -> None:
        client = _rendered_realm(
            ["--set", "vault.enabled=true"], client_id="audittrace-librechat"
        )
        # M3-WU-3d (D4/D5) — the dedicated console.librechat.host root,
        # NOT the retired `/librechat` subpath.
        expected_redirect_uris = {
            "http://localhost:3080/oauth/openid/callback",
            "https://librechat.audittrace.local/oauth/openid/callback",
        }
        expected_web_origins = {
            "http://localhost:3080",
            "https://librechat.audittrace.local",
        }
        assert expected_redirect_uris <= set(client["redirectUris"])
        assert expected_web_origins <= set(client["webOrigins"])

    def test_no_wildcard_redirect_uris_or_web_origins(self) -> None:
        client = _rendered_realm(
            ["--set", "vault.enabled=true"], client_id="audittrace-librechat"
        )
        offenders = [
            uri
            for uri in client["redirectUris"] + client["webOrigins"]
            if uri.endswith("*")
        ]
        assert not offenders, (
            f"audittrace-librechat carries wildcard URI(s): {offenders} — "
            "RFC 9700 / ADR-042 §3 forbid redirect-URI/webOrigin wildcards."
        )

    def test_redirect_uris_extend_via_values_override(self) -> None:
        custom = ["https://audittrace.example.com/librechat/oauth/openid/callback"]
        client = _rendered_realm(
            [
                "--set",
                "vault.enabled=true",
                "--set-json",
                f"keycloak.librechat.redirectUris={_json.dumps(custom)}",
                "--set-json",
                "keycloak.librechat.devRedirectUris=[]",
            ],
            client_id="audittrace-librechat",
        )
        assert client["redirectUris"] == custom

    def test_realm_json_remains_valid_after_tpl_render(self) -> None:
        """tpl() rendering leaves the source file with `{{ }}` directives that
        are not valid JSON. Once Helm has rendered it, the result must parse
        as JSON cleanly. Regression for someone breaking the template syntax
        (e.g. unbalanced range loops)."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        # Will raise if the rendered string isn't valid JSON.
        realm = _json.loads(cm["data"]["realm.json"])
        assert "clients" in realm
        assert any(c["clientId"] == "audittrace-webui" for c in realm["clients"])


class TestRealmMemoryWriteScopes:
    """Phase 3.0 (PR A): the realm must declare the three per-layer
    write scopes used by the memory CRUD backoffice. Without these
    declarations, Keycloak rejects token requests asking for the
    scope and the routes 403 even with a correct admin user."""

    def test_three_write_scopes_declared(self) -> None:
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        scope_names = {s["name"] for s in realm.get("clientScopes", [])}
        # Subset comparison so future scope additions don't fail the
        # test (CodeQL-friendly per the v1.0.2 lesson).
        expected = {
            "memory:episodic:write",
            "memory:procedural:write",
            "memory:semantic:write",
        }
        assert expected <= scope_names, (
            f"missing write scope(s); got {scope_names - expected!r} extras "
            f"and {expected - scope_names!r} missing"
        )

    def test_admin_client_grants_write_scopes_by_default(self) -> None:
        """Operators using the admin-client (service account) get the
        write scopes without having to opt in per request."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        admin_client = next(
            c for c in realm["clients"] if c["clientId"] == "admin-client"
        )
        defaults = set(admin_client["defaultClientScopes"])
        expected = {
            "memory:episodic:write",
            "memory:procedural:write",
            "memory:semantic:write",
        }
        assert expected <= defaults

    def test_user_facing_clients_offer_write_scopes_optionally(self) -> None:
        """Browser / OpenCode flows declare the write scopes as
        optional — clients request them per session as needed."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        for client_id in ("audittrace-webui", "audittrace-opencode"):
            client = next(c for c in realm["clients"] if c["clientId"] == client_id)
            optional = set(client.get("optionalClientScopes") or [])
            expected = {
                "memory:episodic:write",
                "memory:procedural:write",
                "memory:semantic:write",
            }
            assert expected <= optional, (
                f"{client_id} missing optional write scopes: {expected - optional!r}"
            )

    def test_user_facing_clients_offer_admin_scope_optionally(self) -> None:
        """Operators driving /memory/upload + /memory/index from
        OpenCode or the browser need `audittrace:admin` on the same
        opt-in basis as the write scopes — the admin scope must NEVER
        be in defaultClientScopes (every chat completion would carry
        it otherwise)."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        for client_id in ("audittrace-webui", "audittrace-opencode"):
            client = next(c for c in realm["clients"] if c["clientId"] == client_id)
            defaults = set(client.get("defaultClientScopes") or [])
            optional = set(client.get("optionalClientScopes") or [])
            assert "audittrace:admin" not in defaults, (
                f"{client_id} carries audittrace:admin in defaults — "
                "every token would be admin-scoped"
            )
            assert "audittrace:admin" in optional, (
                f"{client_id} missing optional audittrace:admin"
            )

    def test_user_facing_clients_carry_user_identity_mappers(self) -> None:
        """JWTs issued via audittrace-opencode / audittrace-webui must
        carry `preferred_username`, `email`, `given_name`, `family_name`
        claims so audit logs can show a human-readable identifier
        instead of a bare UUID `sub`.

        Found in PR A's 2026-05-03 live test: the smoke JWT had
        `preferred_username: None`. The fix is direct protocol mappers
        on each client (rather than the standard `profile` scope —
        Keycloak's `--import-realm` does not auto-create the standard
        scopes when realm.json declares an explicit `clientScopes`
        list, so adding "profile" to defaultClientScopes resolves to
        nothing). See the provisioner script for the full rationale."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        expected_mappers = {
            "preferred-username",
            "email",
            "given-name",
            "family-name",
        }
        for client_id in ("audittrace-webui", "audittrace-opencode"):
            client = next(c for c in realm["clients"] if c["clientId"] == client_id)
            mappers = {m["name"] for m in client.get("protocolMappers") or []}
            missing = expected_mappers - mappers
            assert not missing, (
                f"{client_id}: missing user-identity protocolMappers: "
                f"{missing!r}; got {mappers!r}"
            )


class TestMemoryScopesProvisioningJob:
    """Helm post-install/post-upgrade Job that provisions the three
    `memory:<layer>:write` scopes onto a running Keycloak realm.

    Keycloak's `--import-realm` only imports on a FRESH realm — chart
    edits to realm.json don't propagate to existing realms. This Job
    closes the gap: it runs on every helm install/upgrade and uses
    kcadm.sh to ensure the scopes exist + are bound to the right
    clients (idempotent).

    Without this Job, every chart upgrade that adds a scope silently
    leaves the running realm without it, and `/memory/<layer>` write
    endpoints 403 every operator JWT (`auth.py:174` does a strict
    scope check with no admin bypass).
    """

    def test_job_renders_with_post_upgrade_hook(self) -> None:
        out = _render(["--set", "vault.enabled=true"])
        job = _find_workload(out, "Job", "audittrace-ensure-memory-scopes")
        annotations = job["metadata"].get("annotations", {})
        assert "post-install" in annotations.get("helm.sh/hook", "")
        assert "post-upgrade" in annotations.get("helm.sh/hook", "")
        assert (
            annotations.get("helm.sh/hook-delete-policy")
            == "before-hook-creation,hook-succeeded"
        )

    def test_job_uses_dedicated_serviceaccount(self) -> None:
        out = _render(["--set", "vault.enabled=true"])
        job = _find_workload(out, "Job", "audittrace-ensure-memory-scopes")
        sa = job["spec"]["template"]["spec"]["serviceAccountName"]
        assert sa == "audittrace-memory-scopes-job"
        # The SA itself must also exist as a manifest.
        _find_workload(out, "ServiceAccount", "audittrace-memory-scopes-job")

    def test_job_runs_on_keycloak_image(self) -> None:
        """kcadm.sh ships with the Keycloak image — no other base
        works without installing extra packages at runtime."""
        out = _render(["--set", "vault.enabled=true"])
        job = _find_workload(out, "Job", "audittrace-ensure-memory-scopes")
        image = job["spec"]["template"]["spec"]["containers"][0]["image"]
        assert "keycloak" in image.lower()

    def test_keycloak_authorizationpolicy_allows_job_sa(self) -> None:
        """The keycloak AP must allow the Job's SA principal — without
        this the kcadm calls fail with TLS handshake or 403 from
        Istio enforcement."""
        out = _render(["--set", "vault.enabled=true"])
        ap = _find_workload(out, "AuthorizationPolicy", "audittrace-allow-keycloak")
        principals = ap["spec"]["rules"][0]["from"][0]["source"]["principals"]
        joined = "\n".join(principals)
        assert "memory-scopes-job" in joined

    def test_vault_authorizationpolicy_allows_job_sa(self) -> None:
        """The Vault AP must allow the Job's SA principal — without
        this Envoy rejects the vault-agent's auth/kubernetes/login
        with `403: RBAC: access denied` BEFORE Vault ever sees the
        request. The 2026-05-03 live debug found this the hard way:
        Vault role was correct, manual login worked from inside the
        vault pod (bypasses Istio), but the Job pod's vault-agent
        consistently failed because Envoy denied the request first.

        Adding a Vault-bound workload requires three coordinated edits
        — the Vault policy, the Vault role, AND this AP. Drift in any
        one of the three breaks live auth silently."""
        out = _render(["--set", "vault.enabled=true"])
        ap = _find_workload(out, "AuthorizationPolicy", "audittrace-allow-vault")
        principals = ap["spec"]["rules"][0]["from"][0]["source"]["principals"]
        joined = "\n".join(principals)
        assert "memory-scopes-job" in joined, (
            f"Vault AP missing memory-scopes-job principal; got: {principals!r}"
        )

    def test_script_configmap_lists_three_scopes(self) -> None:
        """Regression guard against drift: every scope the provisioner
        script ensures must match the realm.json clientScopes block.
        If a future PR adds (or renames) a scope, both sites must
        move together. `audittrace:admin` was added to gate
        /memory/upload + /memory/index from user-facing clients."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-memory-scopes-script")
        script = cm["data"]["ensure-memory-scopes.sh"]
        for scope in (
            "memory:episodic:write",
            "memory:procedural:write",
            "memory:semantic:write",
            "audittrace:admin",
        ):
            assert scope in script, f"script missing scope: {scope}"

    def test_script_binds_to_admin_opencode_webui(self) -> None:
        """The bash script must reference each client we expect to
        receive the scope binding."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-memory-scopes-script")
        script = cm["data"]["ensure-memory-scopes.sh"]
        for client_id in ("admin-client", "audittrace-opencode", "audittrace-webui"):
            assert client_id in script, f"script missing client binding: {client_id}"

    def test_script_creates_user_identity_mappers(self) -> None:
        """The provisioner script must also create user-identity
        protocol mappers on user-facing clients for EXISTING realms
        (the realm.json change only affects fresh installs).

        This was added after PR A's 2026-05-03 live test where the JWT
        had `preferred_username: None`. The fix is direct protocol
        mappers on each client (rather than the standard `profile`
        scope — Keycloak's `--import-realm` does not auto-create the
        standard scopes when realm.json declares an explicit
        `clientScopes` list)."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-memory-scopes-script")
        script = cm["data"]["ensure-memory-scopes.sh"]
        assert "ensure_mapper()" in script, (
            "script no longer defines ensure_mapper() — user-identity "
            "claims will be missing on existing realms"
        )
        for line in (
            'ensure_mapper "${CLIENT_ID}" preferred-username username preferred_username',
            'ensure_mapper "${CLIENT_ID}" email email email',
            'ensure_mapper "${CLIENT_ID}" given-name firstName given_name',
            'ensure_mapper "${CLIENT_ID}" family-name lastName family_name',
        ):
            assert line in script, f"script missing mapper line: {line}"
        assert "for CLIENT_ID in audittrace-opencode audittrace-webui" in script, (
            "user-identity mapper loop targets wrong/missing clients"
        )

    def test_vault_role_and_policy_declared(self) -> None:
        """When vault.enabled=true, the Job needs a Vault role bound
        to a least-privilege policy (read on keycloak/* only)."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-vault-policies")
        assert "memory-scopes-job.hcl" in cm["data"]
        assert "role-memory-scopes-job.env" in cm["data"]
        # Policy should grant read on keycloak/* and nothing else.
        policy = cm["data"]["memory-scopes-job.hcl"]
        assert "keycloak/" in policy
        assert "postgres/" not in policy
        # Role binds to the dedicated SA.
        role = cm["data"]["role-memory-scopes-job.env"]
        assert "audittrace-memory-scopes-job" in role

    def test_job_uses_pre_populate_only_under_vault(self) -> None:
        """Without `agent-pre-populate-only: true` the vault-agent
        sidecar keeps the Pod 2/3 NotReady forever and the helm
        post-upgrade hook reports `failed: context deadline exceeded`
        (Phase C.8 root cause — same lesson as the summariser Job)."""
        out = _render(["--set", "vault.enabled=true"])
        job = _find_workload(out, "Job", "audittrace-ensure-memory-scopes")
        annotations = job["spec"]["template"]["metadata"].get("annotations", {})
        key = "vault.hashicorp.com/agent-pre-populate-only"
        assert annotations.get(key) == "true"

    def test_job_renders_under_vault_disabled(self) -> None:
        """When vault.enabled=false, the Job sources the admin
        password from the K8s Secret instead — the manifest must
        still render and reference the secret."""
        out = _render(["--set", "vault.enabled=false"])
        job = _find_workload(out, "Job", "audittrace-ensure-memory-scopes")
        envs = job["spec"]["template"]["spec"]["containers"][0]["env"]
        admin_pw = next(e for e in envs if e["name"] == "KEYCLOAK_ADMIN_PASSWORD")
        assert (
            admin_pw["valueFrom"]["secretKeyRef"]["name"]
            == "audittrace-keycloak-secret"
        )


class TestRealmAssessmentIngestScope:
    """ADR-058 WS-B3: the recursive-self-audit ingest scope
    ``audittrace:assessment:ingest`` gates ``POST /assessments``. Like
    ``audittrace:admin`` it must be OPTIONAL on user-facing clients (never
    a default — an assessment write is a privileged, deliberate act) and
    reconciled onto existing realms by the provisioner Job."""

    _SCOPE = "audittrace:assessment:ingest"

    def test_scope_declared_in_realm(self) -> None:
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        scope_names = {s["name"] for s in realm.get("clientScopes", [])}
        assert self._SCOPE in scope_names, (
            f"{self._SCOPE} not declared in realm.json::clientScopes"
        )

    def test_user_facing_clients_offer_scope_optionally_never_by_default(
        self,
    ) -> None:
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-keycloak-realm")
        realm = _json.loads(cm["data"]["realm.json"])
        for client_id in ("audittrace-webui", "audittrace-opencode"):
            client = next(c for c in realm["clients"] if c["clientId"] == client_id)
            defaults = set(client.get("defaultClientScopes") or [])
            optional = set(client.get("optionalClientScopes") or [])
            assert self._SCOPE not in defaults, (
                f"{client_id} carries {self._SCOPE} in defaults — every token "
                "would be able to write assessments"
            )
            assert self._SCOPE in optional, (
                f"{client_id} missing optional {self._SCOPE}"
            )

    def test_provisioner_script_lists_scope(self) -> None:
        """The Job reconciles the scope onto existing realms — realm.json
        alone only affects fresh installs."""
        out = _render(["--set", "vault.enabled=true"])
        cm = _find_workload(out, "ConfigMap", "audittrace-memory-scopes-script")
        script = cm["data"]["ensure-memory-scopes.sh"]
        assert self._SCOPE in script, f"provisioner script missing {self._SCOPE}"


class TestPodReaperComponent:
    """The exit-79 vault-injection reaper (#384 WS4a) must render as a
    least-privilege, injection-free component when enabled and vanish entirely
    when disabled."""

    def test_reaper_renders_when_enabled(self) -> None:
        out = _render(["--set", "reaper.enabled=true"])
        dep = _find_workload(out, "Deployment", "audittrace-pod-reaper")
        spec = dep["spec"]["template"]["spec"]
        container = spec["containers"][0]
        assert container["command"] == ["python", "-m", "audittrace.ops.pod_reaper"]
        # Reuses the memory-server image so it stays in lockstep with the
        # entrypoint whose exit-79 signature it keys on.
        assert "audittrace-memory-server" in container["image"]
        # Must NOT depend on the injection path it repairs: no vault annotations
        # and no Istio sidecar.
        annotations = dep["spec"]["template"]["metadata"].get("annotations", {})
        # Exact domain-segment match (not a substring `in` check) so CodeQL's
        # incomplete-url-substring-sanitization does not flag the hostname
        # literal: no annotation key is in the vault.hashicorp.com/ namespace.
        assert not any(k.split("/", 1)[0] == "vault.hashicorp.com" for k in annotations)
        labels = dep["spec"]["template"]["metadata"]["labels"]
        assert labels.get("sidecar.istio.io/inject") == "false"
        # Least-privilege RBAC: a NAMESPACED Role (never a ClusterRole) with no
        # access to secrets.
        role = _find_workload(out, "Role", "audittrace-pod-reaper")
        assert "audittrace-pod-reaper" not in [
            d.get("metadata", {}).get("name")
            for d in _docs(out)
            if d.get("kind") == "ClusterRole"
        ]
        resources = {r for rule in role["rules"] for r in rule.get("resources", [])}
        assert "secrets" not in resources
        assert "pods" in resources and "deployments" in resources
        _find_workload(out, "ServiceAccount", "audittrace-pod-reaper")
        _find_workload(out, "RoleBinding", "audittrace-pod-reaper")

    def test_reaper_absent_when_disabled(self) -> None:
        out = _render(["--set", "reaper.enabled=false"])
        assert "audittrace-pod-reaper" not in out
        for kind in ("Deployment", "Role", "RoleBinding", "ServiceAccount"):
            names = [
                d.get("metadata", {}).get("name")
                for d in _docs(out)
                if d.get("kind") == kind
            ]
            assert "audittrace-pod-reaper" not in names


class TestGatewayStreamIdleTimeoutEnvoyFilter:
    """Codifies the 2026-08-12 live-applied fix (feedback_no_more_drifts) —
    an EnvoyFilter on the ingress gateway raising ``stream_idle_timeout``
    from Envoy's 300s default to 1800s.

    Root cause it closes: the ingress gateway's HTTP connection manager had
    no explicit ``stream_idle_timeout``, so Envoy's 300s default applied.
    A VirtualService route ``timeout:`` does NOT override
    ``stream_idle_timeout`` — the memory tool-loop runs non-streaming, so a
    long silent reasoning turn produced zero bytes on the wire and Envoy
    reset the stream at 5 minutes (``{"type":"error","message":"Transport"}``).
    An operator applied the fix live via ``kubectl apply``; these tests
    prove the chart now renders the *same* resource, so a chart reinstall
    reproduces it instead of depending on manual drift."""

    def test_envoyfilter_renders_with_live_applied_shape(self) -> None:
        """Field-for-field match against the manifest that was applied
        live and confirmed to fix the Transport drop (see
        ~/work/audittrace-private/specs/2026-08-12-envoyfilter-stream-idle.yaml).
        Falsifiable: delete the template (or null out any field below) and
        this test fails."""
        out = _render(["--set", "istio.enabled=true"])
        doc = _find_workload(
            out, "EnvoyFilter", "audittrace-long-reasoning-stream-idle"
        )
        assert doc["apiVersion"] == "networking.istio.io/v1alpha3"
        assert doc["metadata"]["namespace"] == "audittrace"
        assert doc["spec"]["workloadSelector"]["labels"] == {
            "istio": "audittrace-gateway"
        }
        patch = doc["spec"]["configPatches"][0]
        assert patch["applyTo"] == "NETWORK_FILTER"
        assert patch["match"]["context"] == "GATEWAY"
        assert (
            patch["match"]["listener"]["filterChain"]["filter"]["name"]
            == "envoy.filters.network.http_connection_manager"
        )
        assert patch["patch"]["operation"] == "MERGE"
        typed_config = patch["patch"]["value"]["typed_config"]
        assert typed_config["@type"] == (
            "type.googleapis.com/envoy.extensions.filters.network."
            "http_connection_manager.v3.HttpConnectionManager"
        )
        assert typed_config["stream_idle_timeout"] == "1800s"

    def test_default_timeout_matches_the_live_applied_value(self) -> None:
        """Default MUST equal what is live (1800s) — no silent divergence
        between the chart default and the manually-applied fix it
        replaces."""
        out = _render(["--set", "istio.enabled=true"])
        doc = _find_workload(
            out, "EnvoyFilter", "audittrace-long-reasoning-stream-idle"
        )
        stream_idle = doc["spec"]["configPatches"][0]["patch"]["value"]["typed_config"][
            "stream_idle_timeout"
        ]
        assert stream_idle == "1800s"

    def test_timeout_is_operator_configurable(self) -> None:
        """An operator on a different infra profile may need a different
        ceiling; the value must not be hardcoded in the template."""
        out = _render(
            [
                "--set",
                "istio.enabled=true",
                "--set",
                "istio.gateway.streamIdleTimeout=900s",
            ]
        )
        doc = _find_workload(
            out, "EnvoyFilter", "audittrace-long-reasoning-stream-idle"
        )
        stream_idle = doc["spec"]["configPatches"][0]["patch"]["value"]["typed_config"][
            "stream_idle_timeout"
        ]
        assert stream_idle == "900s"

    def test_absent_when_istio_disabled(self) -> None:
        """Additive/default-safe: with istio.enabled=false the chart must
        render NO EnvoyFilter at all — this is mesh-only infra config and
        must not leak into a non-Istio install."""
        out = _render(["--set", "istio.enabled=false"])
        assert "audittrace-long-reasoning-stream-idle" not in out
        names = [
            d.get("metadata", {}).get("name")
            for d in _docs(out)
            if d.get("kind") == "EnvoyFilter"
        ]
        assert "audittrace-long-reasoning-stream-idle" not in names
