"""The image-ingest metrics. A label outside the closed sets is refused before recording."""

from __future__ import annotations

from collections.abc import Iterable

from opentelemetry import metrics

from audittrace.services.image_ingest import metric_labels
from audittrace.services.image_ingest.gates import waiting_now

_meter = metrics.get_meter("audittrace.image_ingest")
_ingest_total = _meter.create_counter("audittrace_image_ingest_total")
_stage_seconds = _meter.create_histogram("audittrace_image_ingest_stage_seconds")
_body_refused_total = _meter.create_counter(
    "audittrace_image_ingest_body_refused_total"
)
_ALLOWED = {
    "stage": metric_labels.STAGES,
    "outcome": metric_labels.OUTCOMES,
    "tier": metric_labels.TIERS,
    "format": metric_labels.FORMATS,
}


def _observe_waiting(_options: object) -> Iterable[metrics.Observation]:
    yield metrics.Observation(waiting_now())


_meter.create_observable_gauge(
    "audittrace_image_ingest_intake_waiting", callbacks=[_observe_waiting]
)


def _checked(labels: dict[str, str]) -> dict[str, str]:
    if set(labels) != metric_labels.LABEL_KEYS:
        raise ValueError("image-ingest metric labels are stage, outcome, tier, format")
    for key, value in labels.items():
        if value not in _ALLOWED[key]:
            raise ValueError(f"image-ingest metric label {key} is outside its set")
    return labels


def count_image_ingest(**labels: str) -> None:
    """Count one item at one stage."""
    _ingest_total.add(1, _checked(labels))


def count_body_refused(*, status: int, reason: str) -> None:
    """Count one request body refused before the handler ran."""
    if metric_labels.BODY_REFUSALS.get(status) != reason:
        raise ValueError("body refusal labels are outside the closed map")
    _body_refused_total.add(1, {"status": str(status), "reason": reason})


def time_stage(seconds: float, **labels: str) -> None:
    """Record how long one stage took."""
    _stage_seconds.record(seconds, _checked(labels))


def format_label(kind: str | None) -> str:
    """The metric label of a sniffed or clean kind."""
    return kind if kind in metric_labels.FORMATS else "none"
