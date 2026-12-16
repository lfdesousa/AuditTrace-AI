"""B6 WEB-SEARCH-AUDITED ADDENDUM-2 -- the chart: C1 (the egress guard and its structural
pin), C3 (the fetcher's Sidecar imports no ServiceEntry), C5 (the deny list EQUALS the
application's refused networks) and the chart half of C4 (no telemetry endpoint).

``test_control_*`` pass at base BY DESIGN: they are the measured neuters of the guard
(``_web_search_egress.check_fetcher_egress``), run on a correct policy plus one mistake.
Every other test is RED at base (no fetcher in the chart, no ``resolver`` module).

Supersedes ``tests/test_chart_web_search.py::test_the_network_policy_is_the_egress_side_address_control``
(gate r2 B1: its helper stayed green on five wrong policies).
"""

from __future__ import annotations

import copy
import importlib
import ipaddress
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import NAMESPACE
from tests._web_search_egress import (
    FETCHER_LABELS,
    GATE_SHAPES,
    MORE_SHAPES,
    REFUSED_IPV4_NETWORKS,
    check_fetcher_egress,
    derived_probes,
    egress_allows,
    egress_policies,
    reference_policy,
    second_policy,
)
from tests.test_chart_web_search import CHART, FETCHER, SEARXNG, _docs, _one, _render


def _in_pin(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip.version == 4 and any(
        ip in ipaddress.ip_network(n) for n in REFUSED_IPV4_NETWORKS
    )


@pytest.fixture
def docs(tmp_path: Path) -> list[dict[str, Any]]:
    return _docs(
        _render(tmp_path, SEARXNG, "vault.enabled=true", "console.enabled=true")
    )


# ------------------------------------------------------- controls (green at base, C1)
def test_control_the_guard_accepts_the_correct_policy() -> None:
    check_fetcher_egress([reference_policy()], refuses=_in_pin)
    inside, outside = derived_probes(REFUSED_IPV4_NETWORKS)
    assert len(inside) == 2 * len(REFUSED_IPV4_NETWORKS) and len(outside) >= len(
        REFUSED_IPV4_NETWORKS
    )


@pytest.mark.parametrize("shape", sorted(GATE_SHAPES))
def test_control_each_of_the_five_gate_shapes_turns_the_guard_red(shape: str) -> None:
    """Gate r2 B1: each shape, ADDED to a correct policy, opens 10/8 and 169.254.169.254."""
    policy = reference_policy()
    GATE_SHAPES[shape](policy)
    with pytest.raises(AssertionError):
        check_fetcher_egress([policy])
    # and not only through the equality pin: the semantic check alone sees it too
    with pytest.raises(AssertionError):
        assert not egress_allows([policy], "10.0.0.1", 443) and not egress_allows(
            [policy], "169.254.169.254", 443
        )


@pytest.mark.parametrize("shape", sorted(MORE_SHAPES))
def test_control_every_other_widening_turns_the_guard_red(shape: str) -> None:
    policy = reference_policy()
    MORE_SHAPES[shape](policy)
    with pytest.raises(AssertionError):
        check_fetcher_egress([policy])


def test_control_a_second_policy_that_selects_the_fetcher_turns_the_guard_red() -> None:
    """NetworkPolicies are additive: the fetcher's own policy can be perfect and the pod open."""
    with pytest.raises(AssertionError, match="policies governing"):
        check_fetcher_egress([reference_policy(), second_policy()])
    assert egress_allows(
        egress_policies([reference_policy(), second_policy()], FETCHER_LABELS),
        "169.254.169.254",
        80,
    )


def test_control_a_deny_list_that_differs_from_the_application_rule_turns_the_guard_red() -> (
    None
):
    """C5: one network the rule refuses is missing from the deny list (the pin is moved
    with it, so only the comparison with the application rule can notice)."""
    shorter = tuple(n for n in REFUSED_IPV4_NETWORKS if n != "198.51.100.0/24")
    with pytest.raises(AssertionError, match="disagree"):
        check_fetcher_egress(
            [reference_policy(shorter)], denied=shorter, refuses=_in_pin
        )
    wider = (*REFUSED_IPV4_NETWORKS, "8.8.8.0/24")
    with pytest.raises(AssertionError, match="disagree"):
        check_fetcher_egress([reference_policy(wider)], denied=wider, refuses=_in_pin)


def test_control_no_policy_at_all_is_not_read_as_closed() -> None:
    with pytest.raises(AssertionError):
        egress_allows([], "10.0.0.1", 443)


# ------------------------------------------------------------------- C1 and C5 (RED)
def test_the_fetchers_egress_is_exactly_the_three_expected_rules_under_every_policy_that_selects_it(
    docs: list[dict[str, Any]],
) -> None:
    resolver = importlib.import_module("audittrace.services.web_search.resolver")
    labels = _one(docs, "Deployment", FETCHER)["spec"]["template"]["metadata"]["labels"]
    check_fetcher_egress(docs, labels, refuses=resolver.address_refused)
    (policy,) = egress_policies(docs, labels)
    assert policy["spec"]["podSelector"] == {
        "matchLabels": {
            "app.kubernetes.io/instance": "audittrace",
            "app.kubernetes.io/component": "web-fetcher",
        }
    }
    (ingress,) = policy["spec"]["ingress"]
    assert ingress == {
        "from": [
            {
                "podSelector": {
                    "matchLabels": {
                        "app.kubernetes.io/instance": "audittrace",
                        "app.kubernetes.io/component": "memory-server",
                    }
                }
            }
        ],
        "ports": [{"protocol": "TCP", "port": 8770}],
    }


def test_the_deny_list_is_the_applications_constant_in_the_values_the_render_and_the_code(
    docs: list[dict[str, Any]],
) -> None:
    resolver = importlib.import_module("audittrace.services.web_search.resolver")
    assert tuple(resolver.REFUSED_IPV4_NETWORKS) == REFUSED_IPV4_NETWORKS
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    assert tuple(values["webSearch"]["fetcher"]["deniedCidrs"]) == REFUSED_IPV4_NETWORKS
    public = _one(docs, "NetworkPolicy", FETCHER)["spec"]["egress"][0]
    assert tuple(public["to"][0]["ipBlock"]["except"]) == REFUSED_IPV4_NETWORKS


def test_a_value_can_add_to_the_deny_list_and_cannot_take_from_it(
    tmp_path: Path,
) -> None:
    fewer = [n for n in REFUSED_IPV4_NETWORKS if n != "169.254.0.0/16"]
    proc = _render(
        tmp_path,
        {"webSearch": {**SEARXNG["webSearch"], "fetcher": {"deniedCidrs": fewer}}},
        "vault.enabled=true",
    )
    assert (
        proc.returncode != 0
        and "webSearch.fetcher.deniedCidrs" in proc.stderr
        and "169.254.0.0/16" in proc.stderr
    )
    more = [*REFUSED_IPV4_NETWORKS, "203.0.114.0/24"]
    rendered = _docs(
        _render(
            tmp_path,
            {"webSearch": {**SEARXNG["webSearch"], "fetcher": {"deniedCidrs": more}}},
            "vault.enabled=true",
        )
    )
    labels = _one(rendered, "Deployment", FETCHER)["spec"]["template"]["metadata"][
        "labels"
    ]
    check_fetcher_egress(rendered, labels, denied=more)


# -------------------------------------------------------------------------- C3 (RED)
def test_the_fetchers_sidecar_imports_istio_system_only_so_no_service_entry_reaches_it(
    docs: list[dict[str, Any]],
) -> None:
    """Gate r2 S1: a provider ServiceEntry is ``exportTo: ["."]``, visible to every sidecar
    of the namespace. Without ``egress.hosts`` the fetcher's Envoy would route a page on an
    engine host by SNI to that entry's own DNS cluster, and ``pages[].address`` would not
    be the address used."""
    # Round 2: SearXNG's own REGISTRY_ONLY Sidecar (tests/test_chart_web_search_searxng.py) is
    # not the fetcher's; the fetcher's is the one that passes unknown destinations.
    (sidecar,) = [
        d
        for d in docs
        if d["kind"] == "Sidecar"
        and d["spec"]["outboundTrafficPolicy"]["mode"] != "REGISTRY_ONLY"
    ]
    assert (
        sidecar["metadata"]["name"] == FETCHER
        and sidecar["metadata"].get("namespace", NAMESPACE) == NAMESPACE
    )
    assert sidecar["spec"]["egress"] == [{"hosts": ["istio-system/*"]}]
    assert sidecar["spec"]["outboundTrafficPolicy"] == {"mode": "ALLOW_ANY"}
    assert set(sidecar["spec"]) == {
        "workloadSelector",
        "egress",
        "outboundTrafficPolicy",
    }
    entries = [d["spec"] for d in docs if d["kind"] == "ServiceEntry"]
    assert entries and all(e["exportTo"] == ["."] for e in entries), (
        "the case the Sidecar guards against is present in this render"
    )


# ------------------------------------------------------------ C4, the chart half (RED)
def test_the_fetcher_gets_no_telemetry_endpoint_and_no_collector_egress(
    docs: list[dict[str, Any]],
) -> None:
    pod = _one(docs, "Deployment", FETCHER)["spec"]["template"]["spec"]
    names = {e["name"] for c in pod["containers"] for e in c.get("env", [])}
    assert not [
        n
        for n in names
        if n.startswith("OTEL_") or "OTLP" in n or "LANGFUSE" in n or "TRACING" in n
    ], names
    server = copy.deepcopy(
        _one(docs, "Deployment", "audittrace-memory-server")["spec"]["template"]["spec"]
    )
    assert [
        e
        for c in server["containers"]
        for e in c.get("env", [])
        if e["name"] == "OTEL_RESOURCE_ATTRIBUTES"
    ], "the memory server keeps its own telemetry"
