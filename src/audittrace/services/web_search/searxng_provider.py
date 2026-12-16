"""SearXNG: ``GET <url>/search?q=...&format=json`` (ADDENDUM-4: ``&engines=...``)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from audittrace.services.web_search import provider_http
from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.provider import SearchProvider
from audittrace.services.web_search.provider_answer import ProviderAnswer

#: A query word that starts with this is read by SearXNG as an engine command.
COMMAND_PREFIX = "!"
COMMAND_MESSAGE = (
    "A search query may not hold a word that starts with '!': the search provider of "
    "this deployment reads it as a command that selects engines."
)


def _shape() -> WebSearchError:
    return WebSearchError(
        "web_search_bad_provider_body",
        502,
        "The search provider answered something this service cannot read.",
        error_detail="the provider reports its engines in a shape this service does not know",
    )


def _names(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(n, str) and n for n in value):
        raise _shape()
    return value


def _reported(document: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The engines the answer names. A key that is absent names nothing; a key that is
    present in any shape other than the measured one is refused (ADDENDUM-4 delta-1 S4)."""
    answered: set[str] = set()
    rows = document.get("results")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        if "engine" in row:
            answered.update(_names([row["engine"]]))
        if "engines" in row:
            answered.update(_names(row["engines"]))
    unresponsive: set[str] = set()
    if "unresponsive_engines" in document:
        failed = document["unresponsive_engines"]
        if not isinstance(failed, list):
            raise _shape()
        for item in failed:
            if not isinstance(item, list) or len(item) != 2:
                raise _shape()
            unresponsive.update(_names(item[:1]))
    return answered, unresponsive


class SearxngProvider(SearchProvider):
    name = "searxng"

    def __init__(self, url: str) -> None:
        self._url = url.rstrip("/")
        self.host = urlsplit(url).hostname or ""

    def refuse_query(self, query: str) -> None:
        if any(word.startswith(COMMAND_PREFIX) for word in query.split()):
            raise WebSearchError(
                "web_search_bad_request",
                400,
                COMMAND_MESSAGE,
                error_detail="invalid request: query",
                param="query",
            )

    async def search(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        max_results: int,
        language: str | None,
        timeout_s: float,
        engines: tuple[str, ...] | None = None,
    ) -> ProviderAnswer:
        params = {"q": query, "format": "json"}
        if language:
            params["language"] = language
        if engines is not None:
            params["engines"] = ",".join(engines)
        document = await provider_http.get_json(
            client, f"{self._url}/search", params=params, timeout_s=timeout_s
        )
        answered: set[str] = set()
        unresponsive: set[str] = set()
        if engines is not None:
            answered, unresponsive = _reported(document)
            if not (answered | unresponsive) <= set(engines):
                raise WebSearchError(
                    "web_search_bad_provider_body",
                    502,
                    "The search provider answered something this service cannot read.",
                    error_detail="the provider reports an engine that was not selected",
                )
        return ProviderAnswer(
            provider_http.cap_results(
                document.get("results"),
                ("title", "url", "content"),
                max_results=max_results,
            ),
            tuple(sorted(answered)),
            tuple(sorted(unresponsive)),
        )
