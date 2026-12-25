"""Assemble the ``audittrace.evidence.v1`` response of the evidence routes."""

from __future__ import annotations

import json
from typing import Any

from audittrace.config import get_settings
from audittrace.services.evidence.integrity_view import integrity_block
from audittrace.services.evidence.visibility import (
    answer_visibility,
    is_cache_hit_summary,
    sources_block,
)

CONTRACT = "audittrace.evidence.v1"

#: The most rows of one message the document serves in ``rows`` (the NEWEST by id, served
#: ascending). A design bound, not a measurement: ``lookup.candidates`` stays the true
#: count and ``rows_truncated`` says the bound cut.
EVIDENCE_ROWS_MAX = 50


def _input_media(row: Any) -> dict[str, Any] | None:
    """The stored canonical JSON, returned parsed: type, size, sha256 per image part,
    never the bytes (the column never holds them)."""
    raw = getattr(row, "input_media", None)
    parsed: dict[str, Any] | None = json.loads(raw) if raw else None
    return parsed


def _output_media(row: Any) -> dict[str, Any] | None:
    """The stored canonical JSON of ``output_media`` (migration 042), returned parsed:
    MIME type, size and sha256 per image, never the bytes."""
    raw = getattr(row, "output_media", None)
    parsed: dict[str, Any] | None = json.loads(raw) if raw else None
    return parsed


def _web_search(row: Any) -> dict[str, Any] | None:
    """The stored canonical JSON of ``web_search`` (migration 043), returned parsed: the
    results, each page read named by its SHA-256 and the policy that applied; never a page."""
    raw = getattr(row, "web_search", None)
    parsed: dict[str, Any] | None = json.loads(raw) if raw else None
    return parsed


def interaction_view(row: Any) -> dict[str, Any]:
    """The 22 keys of the contract's ``interaction`` object (``content_hash`` lives
    under ``integrity``)."""
    return {
        "id": row.id,
        "trace_id": row.trace_id,
        "session_id": row.session_id,
        "client_message_id": row.client_message_id,
        "source": row.source,
        "project": row.project,
        "model": row.model,
        "timestamp": row.timestamp,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "duration_ms": row.duration_ms,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "status": row.status,
        "failure_class": row.failure_class,
        "error_detail": row.error_detail,
        "event_class": row.event_class,
        "user_id": row.user_id,
        "question": row.question,
        "answer": row.answer,
        "input_media": _input_media(row),
        "output_media": _output_media(row),
        "web_search": _web_search(row),
    }


def tool_call_view(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "tool_name": row.tool_name,
        "granted_scope": row.granted_scope,
        "args": row.args,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "duration_ms": row.duration_ms,
        "error": row.error,
        "recall_matches": row.recall_matches,
        "recall_matches_truncated": row.recall_matches_truncated,
    }


def evidence_document(
    *,
    row: Any,
    tool_call_rows: list[Any],
    caller_id: str,
    lookup_by: str,
    lookup_value: str,
    candidates: int,
    rows: list[Any] | None = None,
) -> dict[str, Any]:
    """The document for one interaction row the caller owns.

    ``user_id`` appears once per row view, and is the caller's own sub: no other
    user's id is read into this document. ``rows`` (ascending by id, at most
    ``EVIDENCE_ROWS_MAX``) are all the caller's rows of the looked-up message, each as
    the SAME ``interaction`` / ``integrity`` builders the top level uses; the top level
    stays the newest row (compatibility). ``None`` serves the one row alone.
    """
    tool_calls = [tool_call_view(tc) for tc in tool_call_rows]
    cache_hit_ids = frozenset(
        tc.id for tc in tool_call_rows if is_cache_hit_summary(tc.result_summary)
    )
    served = [row] if rows is None else rows
    return {
        "contract": CONTRACT,
        "lookup": {"by": lookup_by, "value": lookup_value, "candidates": candidates},
        "interaction": interaction_view(row),
        "integrity": integrity_block(row),
        "tool_calls": tool_calls,
        "sources": sources_block(tool_calls, cache_hit_ids),
        "visibility": {
            "answer": answer_visibility(
                owner_is_caller=row.user_id == caller_id,
                readers_raw=get_settings().evidence_service_readers,
            )
        },
        "rows": [
            {"interaction": interaction_view(r), "integrity": integrity_block(r)}
            for r in served
        ],
        "rows_truncated": candidates > len(served),
    }
