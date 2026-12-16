"""The console's Redis connections must survive Envoy's one-hour TCP idle timeout.

Live (laptop rc1c, helm rev 342): the console logged 37 ``Socket closed
unexpectedly`` lines at connect+1h and again at connect+2h. Measured read-only
with ``istioctl proxy-config listener ... -o json`` on Istio 1.29.2: the
``envoy.filters.network.tcp_proxy`` filter has NO ``idleTimeout`` on the console's
outbound listener (10.43.165.131_6379), on the memory-server's, and on the Redis
pod's inbound ``0.0.0.0_6379`` chain, so Envoy's default of 1 h applies on both
sides. TCP keepalive does not reset that timer (it counts payload bytes).

Istio 1.29.2 sources: the outbound TcpProxy takes ``idle_timeout`` from the
DestinationRule ``connectionPool.tcp.idleTimeout`` (``networkfilter.go``); the
inbound TcpProxy takes it only from the proxy metadata (``listener_inbound.go``),
so the Redis side needs an EnvoyFilter (no Redis pod restart).

The chart therefore renders, when ``istio.enabled`` and ``redis.enabled`` and
``istio.redisIdleTimeout.enabled`` (default true):

* a DestinationRule for the Redis master host: ``tcp.idleTimeout`` (default
  ``0s`` = never), ``tcpKeepalive``, ``tls.mode: ISTIO_MUTUAL`` (never DISABLE);
* an EnvoyFilter on the Redis pod: inbound :6379 tcp_proxy ``idle_timeout``.

Neuters (each alone reddens): drop the DestinationRule; wrong host; ``tls.mode``
DISABLE; idleTimeout removed; drop the EnvoyFilter; EnvoyFilter on the wrong port;
EnvoyFilter idle_timeout unset; render with Redis off; ignore the values override.
Mocks: none, ``helm template`` renders the real chart.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from tests._chart_cells import (
    ALL_CELLS,
    BASE_SET,
    CELLS,
    CHART_DIR,
    NAMESPACE,
    RELEASE,
    helm_template,
    objects,
)

HOST = f"{RELEASE}-redis-master.{NAMESPACE}.svc.cluster.local"


def _one(docs: Any, what: str) -> dict[str, Any]:
    found = list(docs)
    assert len(found) == 1, f"expected exactly one {what}, got {len(found)}"
    result: dict[str, Any] = found[0]
    return result


def _dr(cell: str) -> dict[str, Any]:
    rules = [d for d in objects(cell, "DestinationRule") if d["spec"]["host"] == HOST]
    return _one(rules, f"DestinationRule for {HOST} in {cell}")


def _ef(cell: str) -> dict[str, Any]:
    rules = [
        d
        for d in objects(cell, "EnvoyFilter")
        if d["metadata"]["name"].endswith("-redis-tcp-idle")
    ]
    return _one(rules, f"redis EnvoyFilter in {cell}")


@pytest.mark.parametrize("cell", ALL_CELLS)
def test_destination_rule_for_redis_host_in_every_cell(cell: str) -> None:
    pool = _dr(cell)["spec"]["trafficPolicy"]["connectionPool"]["tcp"]
    assert pool["idleTimeout"] == "0s"
    assert pool["tcpKeepalive"] == {"time": "300s", "interval": "75s", "probes": 9}


@pytest.mark.parametrize("cell", ALL_CELLS)
def test_destination_rule_keeps_mutual_tls(cell: str) -> None:
    tls = _dr(cell)["spec"]["trafficPolicy"]["tls"]
    assert tls == {"mode": "ISTIO_MUTUAL"}


@pytest.mark.parametrize("cell", ALL_CELLS)
def test_redis_inbound_envoy_filter_in_every_cell(cell: str) -> None:
    spec = _ef(cell)["spec"]
    assert spec["workloadSelector"]["labels"] == {
        "app.kubernetes.io/name": "redis",
        "app.kubernetes.io/instance": RELEASE,
    }
    (patch,) = spec["configPatches"]
    assert patch["applyTo"] == "NETWORK_FILTER"
    match = patch["match"]
    assert match["context"] == "SIDECAR_INBOUND"
    assert match["listener"]["portNumber"] == 6379
    assert (
        match["listener"]["filterChain"]["filter"]["name"]
        == "envoy.filters.network.tcp_proxy"
    )
    assert patch["patch"]["operation"] == "MERGE"
    cfg = patch["patch"]["value"]["typed_config"]
    assert cfg["@type"].endswith("tcp_proxy.v3.TcpProxy")
    # A1: bounded, so a client lost without FIN/RST cannot hold the Redis side
    # open forever (the sidecar has no keepalive on the inbound listener).
    assert cfg["idle_timeout"] == "604800s"


def test_values_override_reaches_both_objects() -> None:
    docs = helm_template(
        (
            *BASE_SET,
            *CELLS["c1-vault"],
            "istio.redisIdleTimeout.idleTimeout=7200s",
            "istio.redisIdleTimeout.inboundIdleTimeout=3600s",
            "istio.redisIdleTimeout.tcpKeepalive.time=120s",
        )
    )
    dr = _one(
        [
            d
            for d in docs
            if d["kind"] == "DestinationRule" and d["spec"]["host"] == HOST
        ],
        "DestinationRule",
    )
    pool = dr["spec"]["trafficPolicy"]["connectionPool"]["tcp"]
    assert pool["idleTimeout"] == "7200s"
    assert pool["tcpKeepalive"]["time"] == "120s"
    ef = _one(
        [
            d
            for d in docs
            if d["kind"] == "EnvoyFilter"
            and d["metadata"]["name"].endswith("-redis-tcp-idle")
        ],
        "EnvoyFilter",
    )
    value = ef["spec"]["configPatches"][0]["patch"]["value"]
    assert value["typed_config"]["idle_timeout"] == "3600s"


@pytest.mark.parametrize(
    "extra",
    [
        ("redis.enabled=false",),
        ("istio.enabled=false",),
        ("istio.redisIdleTimeout.enabled=false",),
    ],
    ids=["redis-off", "istio-off", "feature-off"],
)
def test_absent_when_redis_istio_or_feature_off(extra: tuple[str, ...]) -> None:
    docs = helm_template((*BASE_SET, *CELLS["c1-vault"], *extra))
    assert not [
        d for d in docs if d["kind"] == "DestinationRule" and d["spec"]["host"] == HOST
    ]
    assert not [
        d
        for d in docs
        if d["kind"] == "EnvoyFilter"
        and d["metadata"]["name"].endswith("-redis-tcp-idle")
    ]


def test_no_other_host_gets_a_new_destination_rule() -> None:
    """Only the Redis rule is new; every other rule is one of the ``-no-mtls`` set."""
    others = {
        d["metadata"]["name"]
        for d in objects("c4-vault-console", "DestinationRule")
        if d["spec"]["host"] != HOST
    }
    assert others, "expected the existing -no-mtls rules to still render"
    assert all(n.endswith("-no-mtls") for n in others), sorted(others)


def test_defaults_documented_in_values() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    block = values["istio"]["redisIdleTimeout"]
    assert block["enabled"] is True
    assert block["idleTimeout"] == "0s"
    assert block["inboundIdleTimeout"] == "604800s"
    assert set(block["tcpKeepalive"]) == {"time", "interval", "probes"}


def test_selector_and_host_match_the_rendered_redis_workload() -> None:
    """A3: a subchart rename or nameOverride must not leave the objects dangling."""
    sts = _one(
        (
            d
            for d in objects("c1-vault", "StatefulSet")
            if d["spec"]
            .get("selector", {})
            .get("matchLabels", {})
            .get("app.kubernetes.io/component")
            == "master"
            and d["spec"]["selector"]["matchLabels"].get("app.kubernetes.io/name")
            == "redis"
        ),
        "redis master StatefulSet",
    )
    pod_labels = sts["spec"]["template"]["metadata"]["labels"]
    selector = _ef("c1-vault")["spec"]["workloadSelector"]["labels"]
    assert selector.items() <= pod_labels.items(), (selector, pod_labels)
    svc = _one(
        (
            d
            for d in objects("c1-vault", "Service")
            if d["spec"].get("selector") == sts["spec"]["selector"]["matchLabels"]
            and d["spec"].get("clusterIP") != "None"
            and not d["metadata"]["name"].endswith(("-metrics", "-metrics-nodeport"))
        ),
        "redis master Service",
    )
    assert _dr("c1-vault")["spec"]["host"] == (
        f"{svc['metadata']['name']}.{NAMESPACE}.svc.cluster.local"
    )
