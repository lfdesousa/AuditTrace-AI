"""The engines of one search: the chart ceiling narrowed by the read policy in force
(ADDENDUM-4). ``None`` = this deployment selects no engines (no ceiling)."""

from __future__ import annotations

from audittrace.services.runtime_config import outcomes as generic
from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.read_policy import ReadPolicy

_KNOWN = frozenset({"all", "listed", "none", "off"})
MESSAGE = (
    "The engine selection in force cannot be applied on this deployment. "
    "An administrator must store a read policy that names allowed engines."
)


def _unresolved(detail: str) -> WebSearchError:
    return WebSearchError(
        "web_search_engines_unresolved", 503, MESSAGE, error_detail=detail
    )


def resolve(ceiling: tuple[str, ...], read: ReadPolicy) -> tuple[str, ...] | None:
    if read.outcome == generic.MISSING:
        return tuple(sorted(ceiling)) or None
    if read.outcome not in _KNOWN:
        if not ceiling:
            return None
        raise _unresolved(f"read policy outcome {read.outcome}")
    if read.engines is None:
        return tuple(sorted(ceiling)) or None
    if not set(read.engines) <= set(ceiling):
        raise _unresolved("the read policy names an engine outside the ceiling")
    return tuple(sorted(read.engines))
