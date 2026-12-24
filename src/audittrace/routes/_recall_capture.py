"""What a recall consulted, as stored on its ``tool_calls`` row (CONSOLE-AUDIT-EVIDENCE WU-B).

Taken from the FULL tool result, before ``result_summary`` is cut to 1000 characters,
and joined BY POSITION with the request-scoped sidecar the recall handlers publish
(``tools/memory_handlers.py``). The sidecar carries what the model-visible result must
not: the tier of each match and whether the caller owns it. No owner id is ever read
into the stored record: a private chunk's ChromaDB id is ``{owner}__{id}``, so the
stored ``id``, and a ``source_ref`` that fell back to it, is the LOGICAL id.

The tool result, the tool message, the cache value and the spans are not touched.
"""

from __future__ import annotations

import logging
from typing import Any

from audittrace.services.memory_keys import logical_id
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


def _join(matches: list[dict[str, Any]], sidecar: Any) -> list[dict[str, Any]]:
    """The sidecar entry of each match, by position. A join by id would be wrong:
    two chunk-less matches share one id. Any length or id mismatch drops the whole
    sidecar."""
    if (
        sidecar is not None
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
    physical = match["id"]
    logical = side.get("logical_id") or logical_id(physical, caller_sub)
    source_ref = match["source_ref"]
    return {
        "id": logical,
        "source_ref": logical if source_ref == physical else source_ref,
        "sha256": match["sha256"],
        "distance": match["distance"],
        "collection": match["source"] if collection is None else collection,
        "tier": side.get("tier"),
        "owner_is_caller": side.get("owner_is_caller"),
    }
