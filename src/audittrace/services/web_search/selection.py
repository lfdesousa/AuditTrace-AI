"""The provider from ONE setting, ``web_search_provider`` (spec section 10)."""

from __future__ import annotations

from audittrace.config import Settings
from audittrace.services.web_search.api_search_provider import ApiSearchProvider
from audittrace.services.web_search.provider import SearchProvider
from audittrace.services.web_search.searxng_provider import SearxngProvider

#: The only accepted values; ``""`` (the default) is "off". Any other value fails at load.
PROVIDERS: tuple[str, ...] = ("", "searxng", "api")


def select_provider(settings: Settings) -> SearchProvider | None:
    """The configured provider, or ``None`` when the feature is off OR the provider named
    has no endpoint (and no key, for ``api``): fail closed to "not configured"."""
    if settings.web_search_provider == "searxng" and settings.web_search_searxng_url:
        return SearxngProvider(settings.web_search_searxng_url)
    if (
        settings.web_search_provider == "api"
        and settings.web_search_api_url
        and settings.web_search_api_key
    ):
        return ApiSearchProvider(
            settings.web_search_api_url, settings.web_search_api_key
        )
    return None
