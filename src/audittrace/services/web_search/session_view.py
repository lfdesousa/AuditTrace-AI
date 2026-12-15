"""How a stored web search shows in the conversation read-back (recall, the session list,
the summariser transcript): the QUERY, the status, counts and the URLs read, never page text
(spec section 9, ADDENDUM-1 S12). The page text is untrusted; it never re-enters a summary."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

#: At most this many searches are listed per session (newest first); the total says how many.
DISPLAY_CAP = 5


def _record(row: Any) -> dict[str, Any]:
    try:
        loaded = json.loads(row.web_search or "{}")
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def urls_read(row: Any) -> list[str]:
    """The URLs of the pages that were actually read (``fetch == "fetched"``)."""
    pages = _record(row).get("pages")
    if not isinstance(pages, list):
        return []
    return [
        str(p["url"])
        for p in pages
        if isinstance(p, dict) and p.get("fetch") == "fetched" and p.get("url")
    ]


def search_entry(row: Any) -> dict[str, Any]:
    """The seven-key view of one stored search."""
    record = _record(row)
    results = record.get("results")
    return {
        "interaction_id": row.id,
        "timestamp": row.timestamp,
        "query": row.question,
        "status": row.status,
        "results": len(results) if isinstance(results, list) else 0,
        "pages_read": len(urls_read(row)),
        "urls": urls_read(row),
    }


def is_search(row: Any) -> bool:
    return getattr(row, "web_search", None) is not None


def attach_searches(
    sessions: list[dict[str, Any]], rows: Iterable[Any]
) -> list[dict[str, Any]]:
    """Add ``web_searches`` (newest first, at most ``DISPLAY_CAP``) and
    ``web_searches_total`` to every session. ``rows`` are search rows of those sessions."""
    by_session: dict[str, list[Any]] = {}
    for row in sorted(rows, key=lambda r: r.timestamp, reverse=True):
        by_session.setdefault(row.session_id, []).append(row)
    for session in sessions:
        found = by_session.get(session["id"], [])
        session["web_searches"] = [search_entry(r) for r in found[:DISPLAY_CAP]]
        session["web_searches_total"] = len(found)
    return sessions
