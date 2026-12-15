"""Body validation of ``POST /v1/web/search`` (spec section 4): a JSON object with the keys
``query`` (1 to 400 characters after trimming, no NUL), ``max_results`` (1 to 8, default 5),
``fetch_pages`` (0 to 3, default 3) and ``language`` (``xx`` or ``xx-YY``). Unknown keys are
refused, so a request can never carry a URL to fetch (ADDENDUM-1 fetch invariant)."""

from __future__ import annotations

import re
from typing import Any

from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.search_request import SearchRequest

QUERY_MAX_CHARS = 400
_LANGUAGE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")
_KEYS = frozenset({"query", "max_results", "fetch_pages", "language"})


def _bad(param: str, message: str) -> WebSearchError:
    return WebSearchError(
        "web_search_bad_request",
        400,
        message,
        error_detail=f"invalid request: {param}",
        param=param,
    )


def storable_query(payload: Any) -> str | None:
    """The trimmed query when it is a string a row can hold (no NUL, encodable, within its
    cap), else ``None``."""
    if not isinstance(payload, dict) or not isinstance(payload.get("query"), str):
        return None
    query: str = payload["query"].strip()
    if not query or len(query) > QUERY_MAX_CHARS or "\x00" in query:
        return None
    try:
        query.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return query


def _bounded_int(
    payload: dict[str, Any], name: str, default: int, low: int, high: int
) -> int:
    value = payload.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise _bad(name, f"{name} must be an integer from {low} to {high}.")
    return value


def parse_request(payload: Any) -> SearchRequest:
    """The request, or a 400 ``WebSearchError`` whose ``param`` names the field."""
    if not isinstance(payload, dict) or set(payload) - _KEYS:
        raise _bad(
            "body", "The body must be a JSON object with only the documented keys."
        )
    query = storable_query(payload)
    if query is None:
        raise _bad("query", "query must be 1 to 400 characters of text.")
    language = payload.get("language")
    if language is not None and not (
        isinstance(language, str) and _LANGUAGE.match(language)
    ):
        raise _bad("language", "language must look like 'fr' or 'fr-CH'.")
    return SearchRequest(
        query=query,
        max_results=_bounded_int(payload, "max_results", 5, 1, 8),
        fetch_pages=_bounded_int(payload, "fetch_pages", 3, 0, 3),
        language=language,
    )
