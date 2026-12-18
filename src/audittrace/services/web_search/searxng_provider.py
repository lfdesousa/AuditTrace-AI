"""SearXNG: ``GET <url>/search?q=...&format=json`` (ADDENDUM-4: ``&engines=...``)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from audittrace.services.web_search import provider_http, searxng_infobox
from audittrace.services.web_search.errors import WebSearchError
from audittrace.services.web_search.provider import SearchProvider
from audittrace.services.web_search.provider_answer import ProviderAnswer
from audittrace.services.web_search.searxng_shape import bad_body, names, shape

#: The (title, url, snippet) keys of a SearXNG result row.
FIELDS = ("title", "url", "content")

#: A query word that starts with this is read by SearXNG as an engine command.
COMMAND_PREFIX = "!"
COMMAND_MESSAGE = (
    "A search query may not hold a word that starts with '!': the search provider of "
    "this deployment reads it as a command that selects engines."
)


def _reported(document: dict[str, Any], boxed: set[str]) -> tuple[set[str], set[str]]:
    """The engines the answer names (result rows and infoboxes, ``boxed``). A key that is absent names nothing; a key that is
    present in any shape other than the measured one is refused (ADDENDUM-4 delta-1 S4)."""
    answered: set[str] = set(boxed)
    rows = document.get("results")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        if "engine" in row:
            answered.update(names([row["engine"]]))
        if "engines" in row:
            answered.update(names(row["engines"]))
    unresponsive: set[str] = set()
    if "unresponsive_engines" in document:
        failed = document["unresponsive_engines"]
        if not isinstance(failed, list):
            raise shape()
        for item in failed:
            if not isinstance(item, list) or len(item) != 2:
                raise shape()
            unresponsive.update(names(item[:1]))
    return answered, unresponsive


def _rows(results: Any, boxes: list[dict[str, Any]]) -> Any:
    """Result rows first, then the infobox rows whose URL is not already a KEPT result row
    (a row ``cap_results`` drops never shadows an infobox). A ``results`` value that is not
    a list is left for ``cap_results`` to refuse."""
    if not isinstance(results, list):
        return results
    kept = provider_http.cap_results(results, FIELDS, max_results=len(results))
    seen = {row.url for row in kept}
    rows = list(results)
    for box in boxes:
        if box["url"] not in seen:
            seen.add(box["url"])
            rows.append(box)
    return rows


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
        boxes, boxed = searxng_infobox.read(document, with_engines=engines is not None)
        answered: set[str] = set()
        unresponsive: set[str] = set()
        if engines is not None:
            answered, unresponsive = _reported(document, boxed)
            if not (answered | unresponsive) <= set(engines):
                raise bad_body("the provider reports an engine that was not selected")
        return ProviderAnswer(
            provider_http.cap_results(
                _rows(document.get("results"), boxes),
                FIELDS,
                max_results=max_results,
            ),
            tuple(sorted(answered)),
            tuple(sorted(unresponsive)),
        )
