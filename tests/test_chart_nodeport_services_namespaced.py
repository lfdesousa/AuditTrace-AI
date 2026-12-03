"""Every rendered NodePort Service carries the release namespace.

Three observability Services (the OTel collector and the RabbitMQ / Redis
metrics NodePorts) rendered with no ``metadata.namespace``. ``kubectl apply``
of the rendered manifest then resolves them against the CURRENT context
namespace, so an install into any namespace other than the default collided
with (or created) a Service in the wrong one and the pre-deploy dry-run
reported "provided port is already allocated" for a defect, not noise.

The guard is scoped to what was proven: every Service of type NodePort, in the
five chart-test cells and the preflight placeholder set, names the release
namespace. Chart-wide namespacing of every kind is NOT asserted here.
"""

from __future__ import annotations

import pytest

from tests._chart_cells import ALL_CELLS, NAMESPACE, objects

EXPECTED_NODEPORT_SERVICES = {
    "audittrace-otel-collector",
    "audittrace-rabbitmq-metrics-nodeport",
    "audittrace-redis-metrics-nodeport",
}


def _nodeport_services(cell: str) -> dict[str, dict]:
    return {
        s["metadata"]["name"]: s
        for s in objects(cell, "Service")
        if s["spec"].get("type") == "NodePort"
    }


@pytest.mark.parametrize("cell", ALL_CELLS)
def test_every_nodeport_service_is_in_the_release_namespace(cell: str) -> None:
    services = _nodeport_services(cell)
    assert services, f"{cell}: no NodePort Service rendered, the guard covers nothing"
    for name, svc in services.items():
        assert svc["metadata"].get("namespace") == NAMESPACE, (
            f"{cell}: Service {name} has namespace "
            f"{svc['metadata'].get('namespace')!r}, expected {NAMESPACE!r}"
        )


@pytest.mark.parametrize("cell", ALL_CELLS)
def test_the_three_observability_nodeports_are_the_ones_covered(cell: str) -> None:
    assert set(_nodeport_services(cell)) >= EXPECTED_NODEPORT_SERVICES
