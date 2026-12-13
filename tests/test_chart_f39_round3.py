"""F39 round 3: the three chart defects the 2026-12-13 laptop run exposed.

D1 -- the Redis master pod never started: the bitnami subchart renders the master
ServiceAccount and the pod with ``automountServiceAccountToken: false``, so the
Vault injector refused the pod ("failed to find service account volume mount").
Both Redis overlays must turn the token mount on; the default render and the
off overlay must keep it off.

D2 -- the console LibreChat pod sat in ``vault-agent-init``: the console egress
NetworkPolicy allowed TCP 8200 only when the BFF used Vault. On the laptop the
BFF keeps its secret from values (the setting is sticky under
``--reset-then-reuse-values``), so the rule was absent while the LibreChat pod's
own Vault Agent needed it; the cluster's NetworkPolicy controller REJECTs, which
Envoy reports as ``503 ... Connection refused``. Measured live (probe pod with the
LibreChat labels: connect failures to the Vault pod; control with the
memory-server labels: HTTP 200). The invariant pinned here: every Vault-injected
pod the console egress policy selects has an 8200 rule to the Vault server pods.

D5 -- one overlay must switch the clients over: ``values-redis-acl.yaml`` and
``values-redis-acl-monitoring.yaml`` set ``memoryServer.redis.username`` and
``console.librechat.redis.enabled``; the off overlay turns both back off. Step C
without the client switch would leave memory-server logging in as the
monitoring-only ``default`` user.

D3 -- ``scripts/setup-vault.sh`` reads the Vault policies and roles from the
in-cluster ConfigMap, which carries the F39 ones only after the chart upgrade that
also restarts Redis (needing role ``redis``). The rollout therefore applies the
ConfigMap alone first (``helm template ... -s templates/vault/configmap-policies.yaml
| kubectl apply -f -``); the tests pin that this single-template render works and
carries exactly what the restart needs.

Falsifiability: each guard was neutered once in the chart source; the results are
in the build record. Mocks: none, ``helm template`` is the system under test.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, CELLS, CHART_DIR, helm_template

OVERLAY_A = CHART_DIR / "values-redis-acl.yaml"
OVERLAY_C = CHART_DIR / "values-redis-acl-monitoring.yaml"
OFF = CHART_DIR / "values-redis-acl-off.yaml"
OVERLAYS = pytest.mark.parametrize("overlay", [OVERLAY_A, OVERLAY_C], ids=["A", "C"])

CONSOLE = (
    *BASE_SET,
    *CELLS["c4-vault-console"],
    "console.networkPolicy.enabled=true",
    "istio.enabled=true",
)
#: the pre-D5 shape: the client switches passed by hand (kept to measure D2 alone).
CONSOLE_REDIS = (
    *CONSOLE,
    "console.librechat.redis.enabled=true",
    "memoryServer.redis.username=memory-server",
)
BFF_FROM_VALUES = ("console.bff.secretSource=values",)

NP = "audittrace-console-egress"
VAULT_SERVER_LABELS = {"app.kubernetes.io/name": "vault", "component": "server"}


def _render(sets: tuple[str, ...], *files: Path) -> list[dict[str, Any]]:
    return list(helm_template(sets, files=tuple(files)))


def _one(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    hits = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(hits) == 1, f"{kind}/{name}: {len(hits)}"
    return hits[0]


# ---- D1: the Redis master pod gets the ServiceAccount token ----------------


def _redis_token_flags(docs: list[dict[str, Any]]) -> tuple[Any, Any]:
    sa = _one(docs, "ServiceAccount", "audittrace-redis-master")
    sts = _one(docs, "StatefulSet", "audittrace-redis-master")
    return (
        sa.get("automountServiceAccountToken"),
        sts["spec"]["template"]["spec"].get("automountServiceAccountToken"),
    )


@OVERLAYS
def test_d1_redis_master_pod_and_serviceaccount_mount_the_token(overlay: Path) -> None:
    assert _redis_token_flags(_render(CONSOLE, overlay)) == (True, True)


def test_d1_default_render_keeps_the_redis_token_off() -> None:
    assert _redis_token_flags(_render(CONSOLE)) == (False, False)


@OVERLAYS
def test_d1_off_overlay_after_the_acl_overlay_turns_the_token_off_again(
    overlay: Path,
) -> None:
    assert _redis_token_flags(_render(CONSOLE, overlay, OFF)) == (False, False)


# ---- D2: console egress to Vault follows the pods that use the Vault Agent --


def _np(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return _one(docs, "NetworkPolicy", NP)


def _selects(selector: dict[str, Any], labels: dict[str, str]) -> bool:
    for k, v in selector.get("matchLabels", {}).items():
        if labels.get(k) != v:
            return False
    for expr in selector.get("matchExpressions", []):
        if expr["operator"] != "In" or labels.get(expr["key"]) not in expr["values"]:
            return False
    return True


def _vault_rules(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        r
        for r in _np(docs)["spec"]["egress"]
        if any(int(p["port"]) == 8200 for p in r.get("ports", []))
    ]


def _injected_pods_selected_by_the_np(
    docs: list[dict[str, Any]],
) -> Iterator[str]:
    selector = _np(docs)["spec"]["podSelector"]
    for d in docs:
        if d["kind"] != "Deployment":
            continue
        tpl = d["spec"]["template"]
        ann = tpl["metadata"].get("annotations") or {}
        if ann.get("vault.hashicorp.com/agent-inject") != "true":
            continue
        if _selects(selector, tpl["metadata"]["labels"]):
            yield d["metadata"]["name"]


@pytest.mark.parametrize("bff", [(), BFF_FROM_VALUES], ids=["bff-vault", "bff-values"])
@pytest.mark.parametrize("redis_on", [True, False], ids=["redis-on", "redis-off"])
def test_d2_every_vault_injected_console_pod_has_an_8200_rule(
    bff: tuple[str, ...], redis_on: bool
) -> None:
    sets = (*(CONSOLE_REDIS if redis_on else CONSOLE), *bff)
    docs = _render(sets, OVERLAY_A) if redis_on else _render(sets)
    injected = sorted(_injected_pods_selected_by_the_np(docs))
    if redis_on:
        assert "audittrace-librechat" in injected, injected
    if injected:
        rules = _vault_rules(docs)
        assert len(rules) == 1, rules
        assert rules[0]["ports"] == [{"protocol": "TCP", "port": 8200}]
        assert rules[0]["to"] == [{"podSelector": {"matchLabels": VAULT_SERVER_LABELS}}]
    else:
        assert _vault_rules(docs) == []


def test_d2_librechat_alone_on_vault_still_gets_the_8200_rule() -> None:
    """The measured live shape: BFF from values, LibreChat on Vault + Redis."""
    docs = _render((*CONSOLE_REDIS, *BFF_FROM_VALUES), OVERLAY_A)
    assert sorted(_injected_pods_selected_by_the_np(docs)) == ["audittrace-librechat"]
    assert len(_vault_rules(docs)) == 1


def test_d2_no_8200_rule_when_no_selected_pod_uses_vault() -> None:
    docs = _render((*CONSOLE, *BFF_FROM_VALUES))
    assert list(_injected_pods_selected_by_the_np(docs)) == []
    assert _vault_rules(docs) == []


def test_d2_the_8200_rule_selects_the_rendered_vault_server_pods() -> None:
    docs = _render(CONSOLE_REDIS, OVERLAY_A)
    sts = _one(docs, "StatefulSet", "audittrace-vault")
    labels = sts["spec"]["template"]["metadata"]["labels"]
    selector = _vault_rules(docs)[0]["to"][0]["podSelector"]
    assert _selects(selector, labels)


# ---- D5: one overlay switches the clients over ------------------------------


def _env(deploy: dict[str, Any], container: str) -> dict[str, Any]:
    spec = deploy["spec"]["template"]["spec"]
    c = next(c for c in spec["containers"] if c["name"] == container)
    return {e["name"]: e for e in c.get("env", [])}


@OVERLAYS
def test_d5_overlay_alone_switches_both_clients_over(overlay: Path) -> None:
    docs = _render(CONSOLE, overlay)
    lc = _env(_one(docs, "Deployment", "audittrace-librechat"), "librechat")
    assert lc["USE_REDIS"]["value"] == "true"
    ms = _env(_one(docs, "Deployment", "audittrace-memory-server"), "memory-server")
    assert ms["AUDITTRACE_REDIS_USERNAME"]["value"] == "memory-server"


@OVERLAYS
def test_d5_off_overlay_alone_switches_both_clients_back(overlay: Path) -> None:
    docs = _render(CONSOLE, overlay, OFF)
    lc = _env(_one(docs, "Deployment", "audittrace-librechat"), "librechat")
    assert "USE_REDIS" not in lc
    ms = _env(_one(docs, "Deployment", "audittrace-memory-server"), "memory-server")
    assert "AUDITTRACE_REDIS_USERNAME" not in ms


def test_d5_default_render_switches_nothing_over() -> None:
    docs = _render(CONSOLE)
    lc = _env(_one(docs, "Deployment", "audittrace-librechat"), "librechat")
    ms = _env(_one(docs, "Deployment", "audittrace-memory-server"), "memory-server")
    assert "USE_REDIS" not in lc
    assert "AUDITTRACE_REDIS_USERNAME" not in ms


@OVERLAYS
def test_d5_the_switches_live_in_the_overlay_files(overlay: Path) -> None:
    """The two switches live in the file (data), never only on a hand-typed --set."""
    data = yaml.safe_load(overlay.read_text())
    assert data["memoryServer"]["redis"]["username"] == "memory-server"
    assert data["console"]["librechat"]["redis"]["enabled"] is True
    off = yaml.safe_load(OFF.read_text())
    assert off["memoryServer"]["redis"]["username"] == ""
    assert off["console"]["librechat"]["redis"]["enabled"] is False


# ---- D3: the ConfigMap-only step delivers what the Redis restart needs ------

POLICIES_TEMPLATE = "templates/vault/configmap-policies.yaml"
F39_POLICY_KEYS = {
    "redis-server.hcl",
    "librechat.hcl",
    "role-redis.env",
    "role-librechat.env",
}


def _policies_only(sets: tuple[str, ...], *files: Path) -> list[dict[str, Any]]:
    """Render ONLY the policies ConfigMap, as the rollout's first step does."""
    helm = shutil.which("helm")
    assert helm is not None, "helm is required on PATH for the chart tests"
    argv = [helm, "template", "audittrace", str(CHART_DIR), "-n", "audittrace"]
    for f in files:
        argv += ["-f", str(f)]
    for item in sets:
        argv += ["--set", item]
    argv += ["-s", POLICIES_TEMPLATE]
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr[-600:]
    return [d for d in yaml.safe_load_all(proc.stdout) if d]


@OVERLAYS
def test_d3_policies_only_render_carries_the_f39_policies_and_roles(
    overlay: Path,
) -> None:
    docs = _policies_only(CONSOLE, overlay)
    assert [(d["kind"], d["metadata"]["name"]) for d in docs] == [
        ("ConfigMap", "audittrace-vault-policies")
    ]
    assert F39_POLICY_KEYS <= set(docs[0]["data"])


def test_d3_policies_only_render_without_the_overlay_carries_none_of_them() -> None:
    docs = _policies_only(CONSOLE)
    assert F39_POLICY_KEYS.isdisjoint(docs[0]["data"])


def test_d3_the_configmap_name_is_the_one_setup_vault_reads() -> None:
    script = (CHART_DIR.parent.parent / "scripts" / "setup-vault.sh").read_text()
    assert 'POLICIES_CM="${RELEASE}-vault-policies"' in script
