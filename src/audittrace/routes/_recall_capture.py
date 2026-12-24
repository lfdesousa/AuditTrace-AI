"""What a recall consulted, as stored on its ``tool_calls`` row (CONSOLE-AUDIT-EVIDENCE WU-B).

Taken from the FULL tool result, before ``result_summary`` is cut to 1000 characters,
and joined BY POSITION with the request-scoped sidecar the recall handlers publish
(``tools/memory_handlers.py``). The sidecar carries what the model-visible result must
not: the tier of each match and whether the caller owns it. No owner id is ever read
into the stored record: a private chunk's ChromaDB id is ``{owner}__{id}`` (twice
when promoted), so the stored ``id``, and a ``source_ref`` that fell back to it,
has EVERY leading owner prefix removed. The sources trailer prints that same
``source_ref``.

The tool result, the tool message, the cache value and the spans are not touched.
"""

from __future__ import annotations

import logging
from typing import Any

from audittrace.services.memory_keys import unprefixed_id
from audittrace.tools.memory_handlers import SIDECAR_FAILED

logger = logging.getLogger(__name__)

#: The most matches one row stores; ``recall_matches_truncated`` says the bound cut.
RECALL_MATCHES_MAX = 50

#: The tools whose matches carry the ADR-060 identity. ``None`` = the collection is
#: the match's own ``source`` field (``recall_semantic`` spans several).
_RECALL_COLLECTIONS: dict[str, str | None] = {
    "recall_semantic": None,
    "recall_decisions": "decisions",
    "recall_skills": "skills",
}


def capture_recall_matches(
    tool_name: str, result: dict[str, Any], sidecar: Any, caller_sub: str
) -> tuple[list[dict[str, Any]] | None, bool | None]:
    """``(recall_matches, recall_matches_truncated)`` of one successful tool call.

    ``(None, None)`` = not captured (not a recall tool, or capture failed: the
    failure is logged with its stack and never reaches the chat turn);
    ``([], False)`` = captured, zero matches. ``sidecar`` is ``None`` on a cache
    hit: tier and ownership are then unknown, and only ``caller_sub``'s own prefix
    can be stripped from an id.
    """
    if tool_name not in _RECALL_COLLECTIONS or sidecar == SIDECAR_FAILED:
        return None, None
    try:
        matches = result["matches"]
        collection = _RECALL_COLLECTIONS[tool_name]
        stored = [
            _stored_match(collection, match, side, caller_sub)
            for match, side in zip(matches, _join(matches, sidecar), strict=True)
        ]
        return stored[:RECALL_MATCHES_MAX], len(stored) > RECALL_MATCHES_MAX
    except Exception:
        logger.exception("recall source capture failed tool=%s", tool_name)
        return None, None


def with_short_source_refs(
    tool_name: str, result: dict[str, Any], sidecar: Any, caller_sub: str
) -> dict[str, Any]:
    """A COPY of ``result`` for the sources trailer only, where a ``source_ref``
    that fell back to the chunk id is the recorded short id. ``result`` itself
    (model message, cache, summary) is never changed. A fault is logged and
    leaves the trailer on the raw result."""
    if tool_name not in _RECALL_COLLECTIONS:
        return result
    try:
        matches = result["matches"]
        sides = _join(matches, sidecar)
        return {
            **result,
            "matches": [
                {**match, "source_ref": _short_ref(match, side, caller_sub)}
                for match, side in zip(matches, sides, strict=True)
            ],
        }
    except Exception:
        logger.exception("recall trailer source refs failed tool=%s", tool_name)
        return result


def _short_id(match: dict[str, Any], side: dict[str, Any], caller_sub: str) -> str:
    """The chunk owner's prefixes removed; with no sidecar, the caller's own."""
    return side.get("logical_id") or unprefixed_id(match["id"], caller_sub)


def _short_ref(match: dict[str, Any], side: dict[str, Any], caller_sub: str) -> str:
    """A file, source or title pointer is kept; an id fallback is the short id."""
    if match["source_ref"] == match["id"]:
        return _short_id(match, side, caller_sub)
    return str(match["source_ref"])


def _join(matches: list[dict[str, Any]], sidecar: Any) -> list[dict[str, Any]]:
    """The sidecar entry of each match, by position. A join by id would be wrong:
    two chunk-less matches share one id. Any length or id mismatch drops the whole
    sidecar, as do a cache hit (``None``) and a failed read (``SIDECAR_FAILED``)."""
    if (
        isinstance(sidecar, list)
        and len(sidecar) == len(matches)
        and all(s["id"] == m["id"] for s, m in zip(sidecar, matches, strict=True))
    ):
        return list(sidecar)
    return [{}] * len(matches)


def _stored_match(
    collection: str | None,
    match: dict[str, Any],
    side: dict[str, Any],
    caller_sub: str,
) -> dict[str, Any]:
    return {
        "id": _short_id(match, side, caller_sub),
        "source_ref": _short_ref(match, side, caller_sub),
        "sha256": match["sha256"],
        "distance": match["distance"],
        "collection": match["source"] if collection is None else collection,
        "tier": side.get("tier"),
        "owner_is_caller": side.get("owner_is_caller"),
    }
