"""The closed sets and the one error of the web-search route (spec section 4, ADDENDUM-1)."""

from __future__ import annotations

#: The ``failure_class`` of a failed row. ``interactions.failure_class`` is ``String(32)``.
FAILURE_CLASSES: frozenset[str] = frozenset(
    {
        "web_search_not_configured",
        "web_search_bad_request",
        "web_search_provider_auth",
        "web_search_provider_error",
        "web_search_provider_timeout",
        "web_search_bad_provider_body",
        "web_search_not_recorded",
        "web_search_rate_limited",
        "web_search_rate_unavailable",
        "web_search_engines_unresolved",
    }
)

#: The closed ``fetch`` code of one page (a refused page is NOT a failed call).
PAGE_FETCH_CODES: frozenset[str] = frozenset(
    {
        "fetched",
        "refused_scheme",
        "refused_url",
        "refused_host",
        "refused_port",
        "refused_address",
        "refused_redirect",
        "refused_content_type",
        "http_error",
        "timeout",
        "fetch_error",
    }
)


class WebSearchError(Exception):
    """A refused or failed CALL: one OpenAI-shaped error AND one ``failed`` row.

    ``message`` is fixed text (never provider text or caller text); ``error_detail`` is the
    short fixed detail stored on the row; ``retry_after`` is set for a 429 only.
    """

    def __init__(
        self,
        failure_class: str,
        status: int,
        message: str,
        *,
        error_detail: str | None = None,
        param: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        if failure_class not in FAILURE_CLASSES:
            raise ValueError(f"unknown web_search failure_class: {failure_class!r}")
        super().__init__(message)
        self.failure_class = failure_class
        self.status = status
        self.message = message
        self.error_detail = error_detail
        self.param = param
        self.retry_after = retry_after
