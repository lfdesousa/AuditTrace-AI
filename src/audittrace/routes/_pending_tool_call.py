"""One in-flight tool-call audit record.

A module of its own so that both the tool loop and the native tool-call
normaliser can build the record without importing each other.
``_memory_tool_loop`` re-exports it, so existing importers are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class PendingToolCall:
    """One in-flight tool-call audit record, awaiting an ``interaction_id``.

    The loop can't write a ``ToolCall`` row directly because the FK to
    ``interactions.id`` requires the parent ``InteractionRecord`` to exist
    first, and the parent row is persisted by the chat handler *after*
    the loop returns. The handler is responsible for flushing these
    records to Postgres once it has the interaction id in hand.

    The ``provenance``/``phase``/``downstream_*``/``*_digest`` fields
    (migration 021, ADR-063 Phase 2 Track B) are ``None`` for every
    Phase 1 own-tool call (the chat tool loop and ``mcp_bridge`` never
    set them) — they exist only so ``services.mcp_broker`` can produce
    the two provenance-tagged rows (``phase="request"`` then
    ``phase="result"``) a brokered call writes, using the SAME
    ``PendingToolCall`` → ``_flush_pending_tool_calls`` path rather than
    a second recorder.

    ``source_refs`` (M3-SOURCES-TRAILER-TRUNCATION-FIX, 2026-08-24) carries
    the distinct ``source_ref`` values (ADR-060 recall identity) extracted
    from the FULL tool result BEFORE ``result_summary`` is truncated to
    1000 chars below. In-memory / per-request only — never persisted to
    the ``tool_calls`` table (no schema change; the audit column stays
    truncated as designed). ``routes/_sources_trailer.py`` reads this
    field directly and MUST NEVER re-derive it by re-parsing
    ``result_summary`` — a multi-match recall's serialized result
    routinely exceeds 1000 chars, which corrupts the JSON at the cut and
    made the trailer inert in production (the bug this field fixes).
    Empty for tools whose result carries no ``matches`` list
    (``read_decision``/``read_skill``) or whose matches carry no
    ``source_ref`` (``recall_recent_sessions``), and for errored calls.
    """

    tool_name: str
    user_id: str
    agent_type: str
    args: str  # JSON-serialised
    result_summary: str | None
    error: str | None
    started_at: datetime
    duration_ms: int | None
    granted_scope: str
    metadata: dict[str, Any] = field(default_factory=dict)
    provenance: str | None = None
    phase: str | None = None
    downstream_server: str | None = None
    downstream_tool: str | None = None
    args_digest: str | None = None
    result_digest: str | None = None
    source_refs: list[str] = field(default_factory=list)
    # CONSOLE-AUDIT-EVIDENCE WU-B (migration 041), persisted. ``None`` = not
    # captured; see ``routes/_recall_capture.py``.
    recall_matches: list[dict[str, Any]] | None = None
    recall_matches_truncated: bool | None = None
