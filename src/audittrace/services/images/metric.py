"""``audittrace_image_generations_total{route,status}`` (IMAGES-AUDITED S6).

``metrics.get_meter`` is a no-op until a MeterProvider is configured, so this is safe
with ``AUDITTRACE_OTLP_ENDPOINT`` unset. Labels are the matched route prefix (or
``default``) and the outcome (``success`` or a ``failure_class`` of the closed set):
bounded sets, never the caller's model string, never user, prompt or host.
"""

from __future__ import annotations

from opentelemetry import metrics

_meter = metrics.get_meter("audittrace.images")

_image_generations_total = _meter.create_counter(
    name="audittrace_image_generations_total",
    description=(
        "Image-generation calls. Labels: route (matched prefix | default), status "
        "(success | an images_* failure class). No PII."
    ),
)


def record_generation(route: str, status: str) -> None:
    _image_generations_total.add(1, {"route": route, "status": status})
