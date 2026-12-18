"""SearXNG answers some engines (Wikipedia) with an INFOBOX and no result row. An infobox is
read as one result: title from ``infobox``, URL from ``id`` (else the first http(s) URL of
``urls``; never invented), snippet from ``content``."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from audittrace.services.web_search.searxng_shape import names, shape


def _is_web_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    parts = urlsplit(value)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _url_of(box: dict[str, Any]) -> str | None:
    if _is_web_url(box.get("id")):
        return str(box["id"])
    links = box.get("urls")
    for link in links if isinstance(links, list) else []:
        if isinstance(link, dict) and _is_web_url(link.get("url")):
            return str(link["url"])
    return None


def read(
    document: dict[str, Any], *, with_engines: bool
) -> tuple[list[dict[str, Any]], set[str]]:
    """``(rows, engines)``: the infobox rows that carry a usable URL, in the key set of a
    result row, and every engine the infoboxes name. An absent ``infoboxes`` key names
    nothing; a present key in any shape other than a list of objects is refused (it
    carries results, so with or without an engine ceiling). The engine NAMES are read, and
    refused in another shape, only ``with_engines`` (a ceiling, delta-1 S4)."""
    if "infoboxes" not in document:
        return [], set()
    boxes = document["infoboxes"]
    if not isinstance(boxes, list):
        raise shape()
    rows: list[dict[str, Any]] = []
    engines: set[str] = set()
    for box in boxes:
        if not isinstance(box, dict):
            raise shape()
        if with_engines and "engine" in box:
            engines.update(names([box["engine"]]))
        if with_engines and "engines" in box:
            engines.update(names(box["engines"]))
        url = _url_of(box)
        if url is not None:
            rows.append(
                {"title": box.get("infobox"), "url": url, "content": box.get("content")}
            )
    return rows, engines
