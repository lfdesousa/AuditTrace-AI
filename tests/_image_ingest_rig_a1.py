"""IR-1 ADDENDUM-1 -- the no-leak rig with a METRICS channel, exception-safe (not a test module).

Gate r1 S6 and advisory: the base rig has no metrics channel and restores the root logger only
on the success path. This rig registers every restore on an ``ExitStack`` (it runs on every exit
path) and adds a real ``MeterProvider`` with an in-memory reader. ``leaks(marker)`` reads what
would SHIP on three channels: ``log:``, ``span:`` and ``metric:`` (metric name, every label key
and every label value of every data point).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from audittrace import telemetry
from tests._image_ingest_rig import LeakRig

#: The closed label vocabulary of the image-ingest metrics (base spec 4.6 plus this addendum).
LABEL_KEYS = frozenset({"stage", "outcome", "tier", "format"})
STAGES = frozenset({"intake", "scan", "sniff", "reencode", "fingerprint", "store"})
OUTCOMES = frozenset({"accepted", "refused", "scan_rejected", "sanitised", "stored", "failed"})
TIERS = frozenset({"private", "corpus"})
FORMATS = frozenset({"gif", "jpeg", "png", "tiff", "webp", "none"})


class LeakRigA1(LeakRig):
    def __init__(self) -> None:
        super().__init__()
        self.reader = InMemoryMetricReader()
        self.meters = MeterProvider(metric_readers=[self.reader])
        self.meter = self.meters.get_meter("image-ingest-test")

    def points(self) -> list[tuple[str, dict[str, Any]]]:
        data = self.reader.get_metrics_data()
        out: list[tuple[str, dict[str, Any]]] = []
        for resource in data.resource_metrics if data else []:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    out.extend((metric.name, dict(point.attributes or {})) for point in metric.data.data_points)
        return out

    def leaks(self, marker: str) -> list[str]:
        found = super().leaks(marker)
        for name, labels in self.points():
            text = [name, *labels.keys(), *(str(v) for v in labels.values())]
            found += [f"metric: {name} {labels}" for part in text if marker in part]
        return found


@contextmanager
def leak_rig_a1(monkeypatch: Any) -> Iterator[LeakRigA1]:
    rig = LeakRigA1()
    root = logging.getLogger()
    with ExitStack() as stack:
        stack.callback(rig.provider.shutdown)
        stack.callback(rig.meters.shutdown)
        stack.callback(root.setLevel, root.level)
        stack.callback(root.removeHandler, rig.handler)
        monkeypatch.setattr(telemetry, "_tracer", rig.provider.get_tracer("image-ingest-test"))
        root.addHandler(rig.handler)
        root.setLevel(logging.DEBUG)
        with rig.provider.get_tracer("image-ingest-test").start_as_current_span("test-root"):
            yield rig
