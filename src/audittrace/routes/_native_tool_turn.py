"""Apply a native tool-call parse to one upstream turn, and record it.

Every reply that holds the markup gets one pending ``tool_calls`` row, one
metric count and one log line. A parsed call becomes an ordinary OpenAI
``tool_calls`` item, so the unchanged loop code decides what happens to it (the
same scope check, envelope and row as a structured call). A failed one is cut
from the answer and replaced by a fixed notice.

The row is pending: it reaches the table only if the turn reaches a flush. The
log line and the metric do not depend on that.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from opentelemetry.trace import Span

from audittrace.identity import UserContext
from audittrace.routes._native_tool_calls import (
    NOTICE,
    NativeCallStreamFilter,
    count_outcome,
    normalise_reply,
)
from audittrace.routes._native_tool_grammar import MAX_PAYLOAD_CHARS, NativeParse
from audittrace.routes._pending_tool_call import PendingToolCall

logger = logging.getLogger(__name__)

_ROW_NAME = "tool_call_normaliser"
_ROW_PROVENANCE = "normalised"
_ROW_SCOPE = "system:normaliser"
# Characters of a refused payload kept in the row.
_PAYLOAD_KEEP = 4000
_SPAN_ATTR = "audittrace.tool_call_normaliser.outcome"


@dataclass(frozen=True)
class StreamTurnEnd:
    """What the stream loop must do when an upstream turn ends."""

    text: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    finish_reason: str | None = None


def _record(
    parse: NativeParse,
    *,
    dialect: str,
    user: UserContext,
    pending: list[PendingToolCall],
    span: Span | None,
) -> None:
    """One row, one count, one log line. Never the payload in the log."""
    failed = parse.outcome != "parsed"
    # The same bound on every path: a stream never buffers more than this.
    kept = parse.payload[: MAX_PAYLOAD_CHARS + 1]
    digest = hashlib.sha256(kept.encode("utf-8", "surrogatepass")).hexdigest()
    args: dict[str, Any] = {
        "version": 1,
        "dialect": dialect,
        "variant": parse.variant,
        "payload_sha256": digest,
        "payload_chars": len(kept),
        "calls": [
            {"name": call["function"]["name"], "id": call["id"]}
            for call in parse.tool_calls
        ],
    }
    if failed:  # on success the answer and the call already show it
        args["payload"] = kept[:_PAYLOAD_KEEP]
        args["payload_truncated"] = len(parse.payload) > _PAYLOAD_KEEP
    pending.append(
        PendingToolCall(
            tool_name=_ROW_NAME,
            user_id=user.user_id,
            agent_type=user.agent_type,
            args=json.dumps(args, ensure_ascii=True, sort_keys=True),
            result_summary=None,
            error=parse.outcome if failed else None,
            started_at=datetime.now(),
            duration_ms=0,
            granted_scope=_ROW_SCOPE,
            provenance=_ROW_PROVENANCE,
            phase="failed" if failed else "parsed",
        )
    )
    count_outcome(dialect, parse.outcome)
    if span is not None:
        span.set_attribute(_SPAN_ATTR, parse.outcome)
    logger.log(
        logging.WARNING if failed else logging.INFO,
        "tool_call_normaliser outcome=%s dialect=%s variant=%s calls=%d payload_sha256=%s",
        parse.outcome,
        dialect,
        parse.variant,
        len(parse.tool_calls),
        digest,
    )


def _failure_text(visible_before: bool) -> str:
    return ("\n\n" if visible_before else "") + NOTICE


def _failure_finish(upstream: Any) -> str:
    # A reply cut by the token limit stays reported as cut.
    return "length" if upstream == "length" else "stop"


def apply_to_body(
    body: dict[str, Any],
    *,
    dialect: str,
    request: dict[str, Any],
    user: UserContext,
    pending: list[PendingToolCall],
    span: Span | None = None,
) -> dict[str, Any]:
    """Non-streamed reply: the body to continue with (the same object if no markup)."""
    choices = body.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return body
    message = choices[0].get("message") or {}
    parse = normalise_reply(
        message.get("content"),
        dialect=dialect,
        request=request,
        structured=any(isinstance(tc, dict) for tc in message.get("tool_calls") or []),
    )
    if parse.outcome == "none":
        return body
    _record(parse, dialect=dialect, user=user, pending=pending, span=span)
    new_message, new_choice = dict(message), dict(choices[0])
    if parse.outcome == "parsed":
        new_message["content"] = parse.visible or None
        new_message["tool_calls"] = list(parse.tool_calls)
        new_choice["finish_reason"] = "tool_calls"
    elif parse.outcome == "conflict":
        new_message["content"] = parse.visible or None
    else:
        new_message["content"] = parse.visible + _failure_text(bool(parse.visible))
        new_message.pop("tool_calls", None)
        new_choice["finish_reason"] = _failure_finish(choices[0].get("finish_reason"))
    new_choice["message"] = new_message
    return {**body, "choices": [new_choice, *choices[1:]]}


def finish_stream_turn(
    stream_filter: NativeCallStreamFilter,
    *,
    dialect: str,
    request: dict[str, Any],
    structured: bool,
    upstream_finish: Any,
    user: UserContext,
    pending: list[PendingToolCall],
    span: Span | None = None,
) -> StreamTurnEnd:
    """Streamed reply, turn complete: parse what the filter buffered."""
    tail, payload = stream_filter.finish()
    if not payload:
        return StreamTurnEnd(text=tail)
    parse = normalise_reply(
        payload, dialect=dialect, request=request, structured=structured
    )
    _record(parse, dialect=dialect, user=user, pending=pending, span=span)
    if parse.outcome == "parsed":
        return StreamTurnEnd(tail, parse.tool_calls, "tool_calls")
    if parse.outcome == "conflict":
        return StreamTurnEnd(text=tail)
    return StreamTurnEnd(
        text=tail + _failure_text(stream_filter.forwarded > 0),
        finish_reason=_failure_finish(upstream_finish),
    )
