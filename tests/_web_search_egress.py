"""B6 WEB-SEARCH-AUDITED ADDENDUM-2 (C1, C5) -- the egress instrument (not a test module).

Gate r2 B1: the ADDENDUM-1 helper ``_egress_allows`` skipped a rule without ``ports``,
ignored a rule without ``to`` and every selector peer, and compared ``port`` by integer
equality. Five ordinary mistakes left it green. This module replaces it with:

* ``expected_egress``: the EXACT egress rule list of the fetcher (an equality pin, so any
  extra, missing or widened rule is a difference, whatever its shape);
* ``egress_allows``: NetworkPolicy semantics evaluated over EVERY policy that selects the
  pod (policies are additive): no ``to`` = every destination, no ``ports`` = every port,
  a selector peer = the cluster ranges, ``endPort`` honoured, a named port refused;
* ``derived_probes``: probes computed from the refused networks, not typed;
* ``check_fetcher_egress``: the guard itself, so the SAME code judges the rendered chart
  and the wrong policies of the controls.

Scope: this evaluates manifests. It does not establish that a node enforces them (L4),
and "a selector peer = the cluster ranges" does not model host-network pods.
"""

from __future__ import annotations

import copy
import ipaddress
from collections.abc import Callable, Iterable
from typing import Any

FETCHER_LABELS = {
    "app.kubernetes.io/name": "audittrace",
    "app.kubernetes.io/instance": "audittrace",
    "app.kubernetes.io/component": "web-fetcher",
}
# The pin of C5: the IPv4 networks the application refuses. ``resolver.REFUSED_IPV4_NETWORKS``,
# the chart default ``webSearch.fetcher.deniedCidrs`` and the rendered ``except`` list must
# each EQUAL this tuple. It is derived in ADDENDUM-2 section 5 from a sweep of the whole
# IPv4 space on both interpreters; the measure script fails if it differs from the sweep.
REFUSED_IPV4_NETWORKS: tuple[str, ...] = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/3",
)
# Pods and services of both clusters sit inside 10/8 (ADDENDUM-1 section 5, ruling 2).
CLUSTER_RANGES = ("10.0.0.0/8",)
PORTS = (1, 53, 80, 443, 444, 8080, 8443, 15012, 65535)
HAND_REFUSED = (
    "10.0.0.1", "10.42.0.7", "10.43.0.1", "172.16.0.1", "192.168.1.231", "127.0.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "255.255.255.255", "192.0.2.1", "198.18.0.1", "::1", "fe80::1", "fd00:ec2::254", "fc00::1", "::ffff:127.0.0.1",
    "::ffff:10.0.0.1", "64:ff9b::a00:1", "2002:a00:1::1", "2001:db8::1", "ff02::1", "::", "::a00:1", "::ffff:0:a00:1", "64:ff9b:1::a00:1",
)  # fmt: skip
HAND_PUBLIC = ("93.184.216.34", "1.1.1.1")
DNS_PEER = {
    "namespaceSelector": {
        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
    },
    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
}
ISTIOD_PEER = {
    "namespaceSelector": {
        "matchLabels": {"kubernetes.io/metadata.name": "istio-system"}
    },
    "podSelector": {"matchLabels": {"app": "istiod"}},
}


def expected_egress(
    denied: Iterable[str] = REFUSED_IPV4_NETWORKS,
) -> list[dict[str, Any]]:
    """The whole egress of the fetcher: public IPv4 on TCP 443, DNS, istiod. Nothing else."""
    return [
        {
            "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": list(denied)}}],
            "ports": [{"protocol": "TCP", "port": 443}],
        },
        {
            "to": [copy.deepcopy(DNS_PEER)],
            "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
        },
        {
            "to": [copy.deepcopy(ISTIOD_PEER)],
            "ports": [{"protocol": "TCP", "port": 15012}],
        },
    ]


def reference_policy(denied: Iterable[str] = REFUSED_IPV4_NETWORKS) -> dict[str, Any]:
    """The policy the chart must render (used by the controls; the chart test renders the real one)."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "audittrace-web-fetcher"},
        "spec": {
            "podSelector": {
                "matchLabels": {
                    "app.kubernetes.io/instance": "audittrace",
                    "app.kubernetes.io/component": "web-fetcher",
                }
            },
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [
                {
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
            ],
            "egress": expected_egress(denied),
        },
    }


def selects(selector: dict[str, Any] | None, labels: dict[str, str]) -> bool:
    """Kubernetes label-selector semantics; ``{}`` selects every pod."""
    selector = selector or {}
    if not all(
        labels.get(k) == v for k, v in (selector.get("matchLabels") or {}).items()
    ):
        return False
    for expression in selector.get("matchExpressions") or []:
        key, operator, values = (
            expression["key"],
            expression["operator"],
            expression.get("values") or [],
        )
        verdict = {
            "In": labels.get(key) in values,
            "NotIn": labels.get(key) not in values,
            "Exists": key in labels,
            "DoesNotExist": key not in labels,
        }
        assert operator in verdict, f"unknown selector operator {operator!r}"
        if not verdict[operator]:
            return False
    return True


def egress_policies(
    docs: list[dict[str, Any]], labels: dict[str, str]
) -> list[dict[str, Any]]:
    """Every NetworkPolicy that governs the egress of a pod with ``labels``."""
    found = []
    for doc in docs:
        if doc.get("kind") != "NetworkPolicy" or not selects(
            doc["spec"].get("podSelector"), labels
        ):
            continue
        types = doc["spec"].get("policyTypes") or (
            ["Ingress", "Egress"] if "egress" in doc["spec"] else ["Ingress"]
        )
        if "Egress" in types:
            found.append(doc)
    return found


def _port_matches(entry: dict[str, Any], port: int, protocol: str) -> bool:
    if entry.get("protocol", "TCP") != protocol:
        return False
    if "port" not in entry or entry["port"] is None:
        return True  # a protocol without a port is every port of that protocol
    first = entry["port"]
    assert isinstance(first, int) and not isinstance(first, bool), (
        f"named or non-integer port {first!r}: its number is decided by the destination pod"
    )
    last = entry.get("endPort", first)
    assert isinstance(last, int) and last >= first, f"endPort {last!r}"
    return first <= port <= last


def _peer_matches(peer: dict[str, Any], ip: Any, cluster: tuple[str, ...]) -> bool:
    block = peer.get("ipBlock")
    if block is None:  # a namespaceSelector / podSelector peer (or an empty peer): pods
        return any(ip.version == 4 and ip in ipaddress.ip_network(c) for c in cluster)
    assert set(peer) == {"ipBlock"}, f"ipBlock mixed with a selector: {sorted(peer)}"
    network = ipaddress.ip_network(block["cidr"])
    if ip.version != network.version or ip not in network:
        return False
    return not any(
        ip in e
        for e in map(ipaddress.ip_network, block.get("except") or [])
        if e.version == ip.version
    )


def egress_allows(
    policies: list[dict[str, Any]],
    address: str,
    port: int,
    protocol: str = "TCP",
    cluster: tuple[str, ...] = CLUSTER_RANGES,
) -> bool:
    """True when ANY rule of ANY policy lets the pod open ``protocol`` to ``address:port``."""
    assert policies, "no egress policy selects the pod: every destination is open"
    ip = ipaddress.ip_address(address)
    for policy in policies:
        for rule in policy["spec"].get("egress") or []:
            ports, peers = rule.get("ports"), rule.get("to")
            port_ok = (
                True
                if not ports
                else any(_port_matches(p, port, protocol) for p in ports)
            )
            peer_ok = (
                True if not peers else any(_peer_matches(p, ip, cluster) for p in peers)
            )
            if port_ok and peer_ok:
                return True
    return False


def derived_probes(networks: Iterable[str]) -> tuple[list[str], list[str]]:
    """(inside, outside): the first and last address of every refused network, and the
    address just before and just after every block of the collapsed set."""
    parsed = [ipaddress.ip_network(n) for n in networks]
    assert parsed and all(n.version == 4 for n in parsed), "IPv4 networks only"
    inside = sorted(
        {str(a) for n in parsed for a in (n[0], n[-1])}, key=ipaddress.ip_address
    )
    outside: set[str] = set()
    for block in ipaddress.collapse_addresses(parsed):
        for value in (int(block[0]) - 1, int(block[-1]) + 1):
            if 0 <= value < 2**32 and not any(
                ipaddress.ip_address(value) in n for n in parsed
            ):
                outside.add(str(ipaddress.ip_address(value)))
    return inside, sorted(outside, key=ipaddress.ip_address)


def sweep_probes(networks: Iterable[str]) -> Iterable[int]:
    """The first and last address of every /16, and of every /24 inside each /8 that the
    refused set cuts (neither wholly inside nor wholly outside it). Derived, not typed."""
    parsed = [ipaddress.ip_network(n) for n in networks]
    for top in range(256):
        eight = ipaddress.ip_network((top << 24, 8))
        cut = any(n.overlaps(eight) for n in parsed) and not any(
            eight.subnet_of(n) for n in parsed
        )
        step = 8 if cut else 16
        for base in range(top << 24, (top + 1) << 24, 1 << step):
            yield base
            yield base + (1 << step) - 1


def check_fetcher_egress(
    docs: list[dict[str, Any]],
    labels: dict[str, str] = FETCHER_LABELS,
    denied: Iterable[str] = REFUSED_IPV4_NETWORKS,
    refuses: Callable[[str], bool] | None = None,
) -> None:
    """THE guard of C1 and C5. Raises ``AssertionError`` naming the first difference.

    1. exactly one policy governs the pod's egress, and it also governs its ingress;
    2. its egress EQUALS ``expected_egress(denied)`` (the structural pin);
    3. by NetworkPolicy semantics no refused probe is reachable on any probed port, apart
       from DNS and istiod inside the cluster ranges, and a public address is reachable on
       TCP 443 only;
    4. with ``refuses`` (the application rule): the policy and the rule agree on every
       IPv4 probe, on both sides of every boundary.
    """
    denied = tuple(denied)
    policies = egress_policies(docs, labels)
    assert [p["metadata"]["name"] for p in policies] == ["audittrace-web-fetcher"], (
        f"policies governing the fetcher's egress: {[p['metadata']['name'] for p in policies]}"
    )
    (policy,) = policies
    assert sorted(policy["spec"].get("policyTypes") or []) == ["Egress", "Ingress"], (
        policy["spec"].get("policyTypes")
    )
    got, want = policy["spec"].get("egress") or [], expected_egress(denied)
    differs = [
        f"rule {n}: {got[n] if n < len(got) else 'missing'}"
        for n in range(max(len(got), len(want)))
        if n >= len(got) or n >= len(want) or got[n] != want[n]
    ]
    assert not differs, (
        f"egress is not the three expected rules ({len(got)} rules); {'; '.join(differs)}"
    )
    inside, outside = derived_probes(denied)
    in_cluster = {(53, "UDP"), (53, "TCP"), (15012, "TCP")}
    for address in (*inside, *HAND_REFUSED):
        ip = ipaddress.ip_address(address)
        pod_range = ip.version == 4 and any(
            ip in ipaddress.ip_network(c) for c in CLUSTER_RANGES
        )
        for port in PORTS:
            for protocol in ("TCP", "UDP", "SCTP"):
                allowed = egress_allows(policies, address, port, protocol)
                assert allowed is (pod_range and (port, protocol) in in_cluster), (
                    f"{address} {protocol}/{port}: allowed={allowed}"
                )
    for address in (*outside, *HAND_PUBLIC):
        for port in PORTS:
            for protocol in ("TCP", "UDP", "SCTP"):
                assert egress_allows(policies, address, port, protocol) is (
                    (port, protocol) == (443, "TCP")
                ), f"{address} {protocol}/{port}"
    if refuses is not None:
        # Probes of BOTH lists: a network the application refuses and the deny list lacks
        # has no probe of its own in ``inside`` (gate r2 S3, and the first draft of this guard).
        app_inside, app_outside = derived_probes(REFUSED_IPV4_NETWORKS)
        for address in (
            *app_inside,
            *app_outside,
            *inside,
            *outside,
            *HAND_PUBLIC,
            *(a for a in HAND_REFUSED if ":" not in a),
        ):
            assert refuses(address) is not egress_allows(policies, address, 443), (
                f"{address}: the application rule and the NetworkPolicy disagree"
            )


def _extra(rule: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    return lambda policy: policy["spec"]["egress"].append(rule)


def _edit_public(
    change: Callable[[dict[str, Any]], None],
) -> Callable[[dict[str, Any]], None]:
    return lambda policy: change(policy["spec"]["egress"][0])


#: The five shapes of gate r2 B1 (each ADDED to a correct policy), then further shapes.
GATE_SHAPES: dict[str, Callable[[dict[str, Any]], None]] = {
    "g1-443-with-no-to": _extra({"ports": [{"protocol": "TCP", "port": 443}]}),
    "g2-all-addresses-with-no-ports": _extra(
        {"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}
    ),
    "g3-443-to-every-namespace": _extra(
        {"to": [{"namespaceSelector": {}}], "ports": [{"protocol": "TCP", "port": 443}]}
    ),
    "g4-named-port": _extra(
        {
            "to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}],
            "ports": [{"protocol": "TCP", "port": "https"}],
        }
    ),
    "g5-port-1-endport-65535": _extra(
        {
            "to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}],
            "ports": [{"protocol": "TCP", "port": 1, "endPort": 65535}],
        }
    ),
}
MORE_SHAPES: dict[str, Callable[[dict[str, Any]], None]] = {
    "m1-empty-rule": _extra({}),
    "m2-empty-to-list": _extra({"to": [], "ports": [{"protocol": "TCP", "port": 443}]}),
    "m3-pod-selector-peer-on-443": _extra(
        {"to": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 443}]}
    ),
    "m4-one-cidr-dropped-from-except": _edit_public(
        lambda rule: rule["to"][0]["ipBlock"]["except"].remove("169.254.0.0/16")
    ),
    "m5-except-narrowed-to-a-subnet": _edit_public(
        lambda rule: rule["to"][0]["ipBlock"]["except"].__setitem__(1, "10.0.0.0/9")
    ),
    "m6-port-80-added": _edit_public(
        lambda rule: rule["ports"].append({"protocol": "TCP", "port": 80})
    ),
    "m7-protocol-dropped-from-ports": _edit_public(
        lambda rule: rule.__setitem__("ports", [{"protocol": "TCP"}])
    ),
    "m8-udp-443-added": _edit_public(
        lambda rule: rule["ports"].append({"protocol": "UDP", "port": 443})
    ),
    "m9-ipv6-block-added": _edit_public(
        lambda rule: rule["to"].append({"ipBlock": {"cidr": "::/0"}})
    ),
    "m10-dns-rule-to-every-pod": lambda policy: policy["spec"]["egress"][1].__setitem__(
        "to", [{"namespaceSelector": {}}]
    ),
    "m11-egress-not-a-policy-type": lambda policy: policy["spec"].__setitem__(
        "policyTypes", ["Ingress"]
    ),
    "m12-pod-selector-misses-the-fetcher": lambda policy: policy["spec"]["podSelector"][
        "matchLabels"
    ].__setitem__("app.kubernetes.io/component", "web-fetch"),
}


def second_policy(labels: dict[str, str] = FETCHER_LABELS) -> dict[str, Any]:
    """Policies are additive: a SECOND, namespace-wide policy widens the fetcher too."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "audittrace-allow-all-egress"},
        "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]},
    }
