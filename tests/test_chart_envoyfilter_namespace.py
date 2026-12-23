"""The stream-idle EnvoyFilter is created in the namespace the gateway runs in.

A workloadSelector only matches pods in the filter's own namespace (or the mesh
root namespace), so with the ingress gateway outside the release namespace the
filter never applied. ``istio.gateway.envoyFilterNamespace`` names where it is
created; empty keeps the release namespace. ``istio.gateway.namespace`` (read by
the TLS-secret and CA-trust lookups) is not what drives this and is unchanged.
"""

from __future__ import annotations

import pytest
import yaml

from tests._chart_cells import BASE_SET, CELLS, NAMESPACE, helm_run, objects


def _is_gateway_filter(doc: dict) -> bool:
    """The stream-idle gateway filter; the Redis tcp-idle filter is a separate one."""
    return doc["metadata"]["name"] == "audittrace-long-reasoning-stream-idle"


def _filters(sets: tuple[str, ...]) -> list[dict]:
    proc = helm_run(sets)
    assert proc.returncode == 0, proc.stderr
    return [
        d
        for d in yaml.safe_load_all(proc.stdout)
        if d and d.get("kind") == "EnvoyFilter" and _is_gateway_filter(d)
    ]


@pytest.mark.parametrize("cell", ["c0-defaults", "c1-vault"])
def test_default_stays_in_the_release_namespace(cell: str) -> None:
    filters = [d for d in objects(cell, "EnvoyFilter") if _is_gateway_filter(d)]
    assert len(filters) == 1
    assert filters[0]["metadata"]["namespace"] == NAMESPACE


def test_override_creates_the_filter_in_that_namespace() -> None:
    (flt,) = _filters(
        (*BASE_SET, *CELLS["c1-vault"], "istio.gateway.envoyFilterNamespace=gw-ns")
    )
    assert flt["metadata"]["namespace"] == "gw-ns"
    assert flt["spec"]["workloadSelector"]["labels"] == {"istio": "audittrace-gateway"}


def test_gateway_namespace_alone_does_not_move_the_filter() -> None:
    (flt,) = _filters((*BASE_SET, *CELLS["c1-vault"], "istio.gateway.namespace=gw-ns"))
    assert flt["metadata"]["namespace"] == NAMESPACE


def test_istio_disabled_renders_no_filter() -> None:
    assert _filters((*BASE_SET, "istio.enabled=false")) == []
