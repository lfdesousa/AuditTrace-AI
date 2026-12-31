"""Normaliser for a model's native tool-call markup: decision and stream filter.

This is work to support the open model ``swiss-ai/Apertus-v1.5-70B``: on some
replies it writes a tool call as text in its own syntax instead of filling the
structured ``tool_calls`` field. One dialect exists, ``apertus-native-v1``.

With no dialect nothing here runs and every reply stays as it came. The
dialect of a model is runtime configuration only: there is no setting and no
chart value for it (see ``tool_call_dialect_for``).

The rules are strict and fail closed: a payload that is not exactly the known
form, that names a tool which was not offered, or that follows a request
already holding the markup, is never executed.

The grammar is in ``_native_tool_grammar``; the audit row, the log line and the
edits of a reply are in ``_native_tool_turn``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from opentelemetry import metrics

from audittrace.config import get_settings
from audittrace.routes._native_tool_grammar import (
    DIALECT_APERTUS as DIALECT_APERTUS,
)
from audittrace.routes._native_tool_grammar import (
    INVOKE_OPEN,
    MARKERS,
    MAX_PAYLOAD_CHARS,
    PREFIX,
    NativeParse,
    find_marker,
)
from audittrace.routes._native_tool_grammar import (
    parse_native_tool_calls as parse_native_tool_calls,
)
from audittrace.services.model_catalogue.catalogue import CATALOGUE

NOTICE_CODE = "AT-TOOLCALL-UNREADABLE"
# English only, by design: the console translates it when it draws the message,
# so the stored answer never depends on a request header.
NOTICE = (
    f"[{NOTICE_CODE}] A tool request from the model could not be read and was not run."
)

# Searched in the request: a superset of both markers. The bare word, without
# brackets, also matches when they were escaped; so does an escaped underscore
# (``tools\\_prefix``, ``tools\\u005fprefix``).
_TAINT_RE = re.compile(rf"tools(?:\\*_|\\+u005[fF])prefix|{re.escape(INVOKE_OPEN)}")

_OUTCOMES = frozenset(
    {
        "parsed",
        "malformed_json",
        "bad_shape",
        "unknown_tool",
        "unterminated",
        "too_large",
        "conflict",
        "untrusted_marker",
    }
)

_meter = metrics.get_meter("audittrace.tool_call_normaliser")
_normaliser_total = _meter.create_counter(
    name="audittrace_tool_call_normaliser_total",
    description="Native tool-call normalisations. Labels: dialect, outcome. No PII.",
)


def count_outcome(dialect: str, outcome: str) -> None:
    """Count one normalisation. A value outside the closed set is a bug."""
    if outcome not in _OUTCOMES:
        raise ValueError("tool_call_normaliser metric label outside its closed set")
    _normaliser_total.add(1, {"dialect": dialect, "outcome": outcome})


def tool_call_dialect_for(model: str) -> str | None:
    """The dialect of *model*; ``None`` means off.

    It is the ``tool_call_dialect`` key of the runtime model catalogue's entry and
    nothing else (never a setting or a chart value). ``None`` when the catalogue is
    switched off or unavailable, or the entry has no key; an absent model is the
    default entry's. Reads the held state only: no I/O.
    """
    if not get_settings().model_catalogue_enabled:
        return None
    return CATALOGUE.dialect_of(model)


def offered_tool_names(request: dict[str, Any]) -> frozenset[str]:
    """The names a native call may use in this request, after ``tool_choice``."""
    names: set[str] = set()
    for tool in request.get("tools") or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            names.add(function["name"])
    choice = request.get("tool_choice")
    if choice in (None, "auto", "required"):
        return frozenset(names)
    if isinstance(choice, dict) and choice.get("type") == "function":
        function = choice.get("function")
        named = function.get("name") if isinstance(function, dict) else None
        if isinstance(named, str):
            return frozenset({named}) & names
    return frozenset()  # ``none`` and every unknown value offer nothing


def _part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    text = part.get("text") if isinstance(part, dict) else None
    return text if isinstance(text, str) else ""


def _searched_texts(messages: Any, tools: Any) -> Iterator[str]:
    """Every text of the request that is searched for the markup."""
    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, dict) and message.get("role") == "assistant":
            continue
        yield json.dumps(message, ensure_ascii=False, default=str)
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            # An engine may join text parts, so a marker cut in two is whole
            # to the model: search them joined as well.
            yield "".join(_part_text(part) for part in content)
    for tool in tools if isinstance(tools, list) else []:
        # Names, descriptions and parameter schemas reach the model too.
        yield json.dumps(tool, ensure_ascii=False, default=str)


def request_carries_marker(messages: Any, tools: Any = None) -> bool:
    """Does a non-assistant message or an offered tool hold the markup?

    A quoted marker must never become a call, so whole messages are searched:
    tool results and every other field, plus text parts joined with no
    separator. ``assistant`` messages are not searched (a stated limit).
    """
    return any(_TAINT_RE.search(text) for text in _searched_texts(messages, tools))


def normalise_reply(
    content: Any, *, dialect: str, request: dict[str, Any], structured: bool
) -> NativeParse:
    """Decide what one upstream reply means, given the request that produced it.

    ``structured`` says the reply already has ``tool_calls``: those win and the
    markup is only cut (``conflict``).
    """
    text = content if isinstance(content, str) else ""
    hit = find_marker(text, final=True) if dialect == DIALECT_APERTUS else None
    if hit is None:
        return NativeParse("none", text)
    at, marker, _ = hit
    variant = "tools_prefix" if marker == PREFIX else "invoke"
    if structured:
        return NativeParse("conflict", text[:at], (), variant, text[at:])
    if request_carries_marker(request.get("messages"), request.get("tools")):
        return NativeParse("untrusted_marker", text[:at], (), variant, text[at:])
    return parse_native_tool_calls(
        text,
        dialect=dialect,
        offered=offered_tool_names(request),
        parallel=request.get("parallel_tool_calls") is not False,
    )


class NativeCallStreamFilter:
    """One per upstream turn.

    Forwards text as it arrives, holds back only a tail that could start a
    marker, and buffers (bounded) from the marker on.
    """

    def __init__(self, dialect: str) -> None:
        self._on = dialect == DIALECT_APERTUS
        self._pending = ""
        self._buffer: str | None = None
        self.forwarded = 0

    def _emit(self, text: str) -> str:
        self.forwarded += len(text)
        return text

    def _take(self, text: str) -> None:
        held = self._buffer or ""
        room = max(MAX_PAYLOAD_CHARS + 1 - len(held), 0)
        self._buffer = held + text[:room]

    def feed(self, piece: str) -> str:
        """The part of the stream that may be forwarded now."""
        if not self._on:
            return self._emit(piece)
        if self._buffer is not None:
            self._take(piece)
            return ""
        self._pending += piece
        hit = find_marker(self._pending, final=False)
        if hit is not None and hit[2]:
            out, rest = self._pending[: hit[0]], self._pending[hit[0] :]
            self._pending = ""
            self._take(rest)
            return self._emit(out)
        if hit is not None:  # ``<invoke>`` not decided yet
            keep_from = hit[0]
        else:
            keep = max(
                (
                    size
                    for marker in MARKERS
                    for size in range(1, len(marker))
                    if self._pending.endswith(marker[:size])
                ),
                default=0,
            )
            keep_from = len(self._pending) - keep
        out, self._pending = self._pending[:keep_from], self._pending[keep_from:]
        return self._emit(out)

    def filter_chunk(self, chunk: dict[str, Any]) -> None:
        """Replace the content delta of a parsed SSE chunk by the forwardable part."""
        choices = chunk.get("choices") or []
        delta = (choices[0].get("delta") or {}) if choices else {}
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            delta["content"] = self.feed(piece)

    def finish(self) -> tuple[str, str]:
        """``(text still to forward, buffered payload)``. Undecided text is prose."""
        if self._buffer is not None:
            return "", self._buffer
        out, self._pending = self._pending, ""
        return self._emit(out), ""
