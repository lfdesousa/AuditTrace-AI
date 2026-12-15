"""``audittrace_web_search_total{stage,status}`` (spec section 13).

``metrics.get_meter`` is a no-op until a MeterProvider is configured. Labels are closed:
``stage`` in {query, fetch}; ``status`` is ``success`` or a failure class (stage ``query``)
or a page ``fetch`` code (stage ``fetch``). Never a query, a URL or a host.
"""

from __future__ import annotations

from opentelemetry import metrics

from audittrace.services.web_search.errors import FAILURE_CLASSES, PAGE_FETCH_CODES

_meter = metrics.get_meter("audittrace.web_search")

_web_search_total = _meter.create_counter(
    name="audittrace_web_search_total",
    description=(
        "Web-search calls (stage=query) and page fetches (stage=fetch). Labels: stage, "
        "status (success | a web_search_* failure class | a page fetch code). No PII."
    ),
)

_STATUSES: dict[str, frozenset[str]] = {
    "query": FAILURE_CLASSES | {"success"},
    "fetch": PAGE_FETCH_CODES,
}


def record_search(stage: str, status: str) -> None:
    """Count one stage outcome. A value outside the closed sets is a programming error."""
    if stage not in _STATUSES or status not in _STATUSES[stage]:
        raise ValueError("web_search metric label outside its closed set")
    _web_search_total.add(1, {"stage": stage, "status": status})
