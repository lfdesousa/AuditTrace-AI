"""The refusals of a SearXNG answer whose shape this service does not know."""

from __future__ import annotations

from typing import Any

from audittrace.services.web_search.errors import WebSearchError


def bad_body(detail: str) -> WebSearchError:
    return WebSearchError(
        "web_search_bad_provider_body",
        502,
        "The search provider answered something this service cannot read.",
        error_detail=detail,
    )


def shape() -> WebSearchError:
    return bad_body(
        "the provider reports its engines in a shape this service does not know"
    )


def names(value: Any) -> list[str]:
    """``value`` as a list of non-empty engine names, or the shape refusal."""
    if not isinstance(value, list) or not all(isinstance(n, str) and n for n in value):
        raise shape()
    return value
