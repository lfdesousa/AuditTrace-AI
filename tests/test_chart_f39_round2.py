"""F39 round 2: allow-vault principals and console egress :6379 (chart renders).

F1 (r1 verdict): the two Vault-Agent-injected workloads F39 adds (the Redis
master, SA ``audittrace-redis-master``, and the console LibreChat pod, SA
``audittrace-librechat``) must be principals of ``allow-vault``; otherwise
Envoy answers the agent login with ``403 RBAC: access denied`` and the pod never
starts (the 2026-05-03 / 2026-05-13 class). The invariant is the repo's own
drift guard (``tests/test_chart_drift_guards.py`` helpers) applied to the F39
renders, which the existing guard never sees.

F2 (r1 verdict): the console egress NetworkPolicy must allow TCP 6379 to the
Redis master pods, and only when the console uses Redis.

Falsifiability: each guard was neutered once in the chart source; the results
are in the build record. Mocks: none, ``helm template`` is the system under test.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from tests._chart_cells import BASE_SET, CHART_DIR, helm_template
from tests.test_chart_drift_guards import (
    _ap_principals,
    _sa_principal,
    _vault_injected_workloads,
)

OVERLAY_A = CHART_DIR / "values-redis-acl.yaml"
OVERLAY_C = CHART_DIR / "values-redis-acl-monitoring.yaml"
LAPTOP = CHART_DIR / "values-laptop.yaml"
VAULT_ON = (*BASE_SET, "vault.enabled=true", "istio.enabled=true")
CONSOLE_REDIS = (
    *VAULT_ON,
    "console.enabled=true",
    "console.librechat.redis.enabled=true",
    "memoryServer.redis.username=memory-server",
)
REDIS_SA = "audittrace-redis-master"
CONSOLE_SA = "audittrace-librechat"
AP = "audittrace-allow-vault"


def _is_vault_annotation(key: str) -> bool:
    """True for a ``vault.hashicorp.com/<name>`` annotation key.

    A Kubernetes annotation key is ``<prefix>/<name>``, not a URL: the prefix is
    compared structurally (exact first segment) instead of by substring, so the
    CodeQL URL-substring rule has nothing to flag. Same truth table as
    a plain string-prefix test of ``vault.hashicorp.com/``.
    """
    return key.partition("/")[:2] == ("vault.hashicorp.com", "/")


def _render(sets: tuple[str, ...], *files: Path) -> list[dict[str, Any]]:
    return list(helm_template(sets, files=tuple(files)))


def _egress_ports(docs: list[dict[str, Any]]) -> set[int]:
    pol = next(
        d
        for d in docs
        if d["kind"] == "NetworkPolicy"
        and d["metadata"]["name"] == "audittrace-console-egress"
    )
    return {int(p["port"]) for r in pol["spec"]["egress"] for p in r.get("ports", [])}


def _redis_rule(docs: list[dict[str, Any]]) -> dict[str, Any]:
    pol = next(
        d
        for d in docs
        if d["kind"] == "NetworkPolicy"
        and d["metadata"]["name"] == "audittrace-console-egress"
    )
    rules = [
        r
        for r in pol["spec"]["egress"]
        if any(int(p["port"]) == 6379 for p in r.get("ports", []))
    ]
    assert len(rules) == 1, rules
    return rules[0]


@pytest.mark.parametrize("overlay", [OVERLAY_A, OVERLAY_C], ids=["A", "C"])
class TestAllowVaultCoversF39Workloads:
    def test_every_vault_injected_sa_is_a_principal(self, overlay: Path) -> None:
        docs = _render(CONSOLE_REDIS, overlay)
        workloads = _vault_injected_workloads(docs)
        sas = {w["sa"] for w in workloads}
        # the render really contains both new workloads (guard is not vacuous)
        assert {REDIS_SA, CONSOLE_SA} <= sas, sas
        principals = _ap_principals(docs, AP)
        missing = [w for w in workloads if _sa_principal(w["sa"]) not in principals]
        assert not missing, f"not in {AP}: {missing}"

    def test_redis_master_role_is_redis(self, overlay: Path) -> None:
        docs = _render(CONSOLE_REDIS, overlay)
        roles = {w["sa"]: w["role"] for w in _vault_injected_workloads(docs)}
        assert roles[REDIS_SA] == "redis"
        assert roles[CONSOLE_SA] == "librechat"

    def test_console_principal_absent_when_console_redis_off(
        self, overlay: Path
    ) -> None:
        # F39 r3 (D5): the overlay switches the console on; an explicit --set wins.
        sets = (
            *VAULT_ON,
            "console.enabled=true",
            "console.librechat.redis.enabled=false",
        )
        principals = _ap_principals(_render(sets, overlay), AP)
        assert _sa_principal(REDIS_SA) in principals
        assert _sa_principal(CONSOLE_SA) not in principals


class TestAllowVaultOffByDefault:
    def test_no_f39_principals_without_overlay(self) -> None:
        principals = _ap_principals(_render((*VAULT_ON, "console.enabled=true")), AP)
        assert _sa_principal(REDIS_SA) not in principals
        assert _sa_principal(CONSOLE_SA) not in principals


class TestConsoleEgressRedis:
    def test_6379_allowed_to_redis_master_when_console_redis_on(self) -> None:
        docs = _render(CONSOLE_REDIS, LAPTOP, OVERLAY_A)
        assert 6379 in _egress_ports(docs)
        rule = _redis_rule(docs)
        assert rule["ports"] == [{"protocol": "TCP", "port": 6379}]
        assert rule["to"] == [
            {
                "podSelector": {
                    "matchLabels": {
                        "app.kubernetes.io/instance": "audittrace",
                        "app.kubernetes.io/name": "redis",
                        "app.kubernetes.io/component": "master",
                    }
                }
            }
        ]

    def test_6379_absent_when_console_redis_off(self) -> None:
        docs = _render((*VAULT_ON, "console.enabled=true"), LAPTOP)
        assert 6379 not in _egress_ports(docs)

    def test_6379_absent_when_console_redis_off_even_with_acl_overlay(self) -> None:
        # F39 r3 (D5): the overlay switches the console on; an explicit --set wins.
        sets = (
            *VAULT_ON,
            "console.enabled=true",
            "console.librechat.redis.enabled=false",
        )
        docs = _render(sets, LAPTOP, OVERLAY_A)
        assert 6379 not in _egress_ports(docs)

    def test_master_label_matches_the_rendered_redis_pods(self) -> None:
        docs = _render(CONSOLE_REDIS, LAPTOP, OVERLAY_A)
        sts = next(
            d
            for d in docs
            if d["kind"] == "StatefulSet"
            and d["metadata"]["name"] == "audittrace-redis-master"
        )
        labels = sts["spec"]["template"]["metadata"]["labels"]
        sel = _redis_rule(docs)["to"][0]["podSelector"]["matchLabels"]
        assert sel.items() <= labels.items()


OFF = CHART_DIR / "values-redis-acl-off.yaml"
REVERT_SETS = (
    "console.librechat.redis.enabled=false",
    "memoryServer.redis.username=",
)


def _redis_objects(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Redis StatefulSet, ConfigMaps and allow-vault, comparable across renders.

    The generated Secret is dropped (random password) and the pod's
    ``checksum/secret`` with it; the vault annotations are asserted separately.
    """
    out = []
    for d in docs:
        name = d["metadata"]["name"]
        if d["kind"] not in {"StatefulSet", "ConfigMap"} or "redis" not in name:
            continue
        d = copy.deepcopy(d)
        if d["kind"] == "StatefulSet":
            ann = d["spec"]["template"]["metadata"]["annotations"]
            ann.pop("checksum/secret", None)
            for k in [k for k in ann if _is_vault_annotation(k)]:
                ann.pop(k)
        out.append(d)
    return sorted(out, key=lambda d: (d["kind"], d["metadata"]["name"]))


@pytest.mark.parametrize("overlay", [OVERLAY_A, OVERLAY_C], ids=["A", "C"])
class TestRevertOverlayUnderReuseValues:
    """F3: helm sticky overlays. ``-f ACL -f OFF`` plus the explicit client
    reverts must render exactly like never having used the ACL overlay."""

    def test_acl_then_off_equals_never_enabled(self, overlay: Path) -> None:
        base = (*VAULT_ON, "console.enabled=true")
        never = _redis_objects(_render(base))
        reverted = _redis_objects(_render((*CONSOLE_REDIS, *REVERT_SETS), overlay, OFF))
        assert reverted == never
        sts = next(
            d
            for d in _render((*CONSOLE_REDIS, *REVERT_SETS), overlay, OFF)
            if d["kind"] == "StatefulSet"
            and d["metadata"]["name"] == "audittrace-redis-master"
        )
        ann = sts["spec"]["template"]["metadata"]["annotations"]
        assert ann["vault.hashicorp.com/agent-inject"] == "false"
        assert all(
            v == ""
            for k, v in ann.items()
            if _is_vault_annotation(k) and k != "vault.hashicorp.com/agent-inject"
        )

    def test_acl_then_off_leaves_no_acl_principal_or_policy(
        self, overlay: Path
    ) -> None:
        docs = _render((*CONSOLE_REDIS, *REVERT_SETS), LAPTOP, overlay, OFF)
        principals = _ap_principals(docs, AP)
        assert _sa_principal(REDIS_SA) not in principals
        assert _sa_principal(CONSOLE_SA) not in principals
        assert 6379 not in _egress_ports(docs)

    def test_without_off_overlay_the_acl_is_still_rendered(self, overlay: Path) -> None:
        """Documents why the off overlay exists: dropping only the ACL overlay
        is not modelled by reuse-values, the stored values stay."""
        docs = _render((*CONSOLE_REDIS, *REVERT_SETS), overlay)
        sts = next(
            d
            for d in docs
            if d["kind"] == "StatefulSet"
            and d["metadata"]["name"] == "audittrace-redis-master"
        )
        ann = sts["spec"]["template"]["metadata"]["annotations"]
        assert ann["vault.hashicorp.com/role"] == "redis"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("vault.hashicorp.com/agent-inject", True),
        ("vault.hashicorp.com/", True),
        ("vault.hashicorp.com", False),
        ("vault.hashicorp.com.evil/x", False),
        ("x/vault.hashicorp.com/y", False),
        ("vault", False),
        ("", False),
    ],
)
def test_is_vault_annotation_truth_table(key: str, expected: bool) -> None:
    assert _is_vault_annotation(key) is expected
