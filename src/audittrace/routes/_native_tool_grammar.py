"""Strict grammar of a model's native tool-call markup (``apertus-native-v1``).

Work to support the open model ``swiss-ai/Apertus-v1.5-70B``. The first marker
starts the payload, which must run to the end of the reply:

    <|tools_prefix|> ARRAY      1..16 objects, each ``{name: {arguments}}``
    <invoke> OBJECT </invoke>   ``{"name": str, "arguments": object}``

Anything else is refused. Parsing is pure CPU on a bounded string and returns
for every input: it never raises.
"""

from __future__ import annotations

import json
import math
import re
import secrets
from dataclasses import dataclass
from typing import Any

from audittrace.services.model_catalogue.dialects import (
    DIALECT_APERTUS as DIALECT_APERTUS,
)

MAX_PAYLOAD_CHARS = 32768
_MAX_CALLS = 16
# Whitespace allowed between ``<invoke>`` and ``{``; beyond it the tag is prose.
_INVOKE_WS_MAX = 32

PREFIX = "<|tools_prefix|>"
INVOKE_OPEN = "<invoke>"
_INVOKE_CLOSE = "</invoke>"
MARKERS = (PREFIX, INVOKE_OPEN)
_MARKER_RE = re.compile("|".join(re.escape(marker) for marker in MARKERS))
_JSON_WS = " \t\n\r"


@dataclass(frozen=True)
class NativeParse:
    """What one reply held. ``outcome`` is ``none`` or one of the closed set."""

    outcome: str
    visible: str
    tool_calls: tuple[dict[str, Any], ...] = ()
    variant: str | None = None
    payload: str = ""


class _ShapeError(ValueError):
    """A duplicate member: valid JSON for Python, refused here."""


def _invoke_state(text: str, at: int) -> str:
    """``yes`` if the ``<invoke>`` at *at* opens a payload, ``no`` if it is prose,
    ``open`` if the text ends before that can be told."""
    start = at + len(INVOKE_OPEN)
    blanks = 0
    for char in text[start : start + _INVOKE_WS_MAX + 1]:
        if char not in _JSON_WS:
            return "yes" if char == "{" else "no"
        blanks += 1
    return "no" if blanks > _INVOKE_WS_MAX else "open"


def find_marker(text: str, *, final: bool) -> tuple[int, str, bool] | None:
    """The first marker that starts a payload: ``(offset, marker, decided)``.

    One pass over *text*: the markers cannot overlap each other.
    """
    for match in _MARKER_RE.finditer(text):
        at, marker = match.start(), match.group()
        if marker == PREFIX:
            return at, marker, True
        state = _invoke_state(text, at)
        if state == "yes":
            return at, marker, True
        if state == "open" and not final:
            return at, marker, False
    return None


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _ShapeError("duplicate member")
        out[key] = value
    return out


def _refuse_constant(token: str) -> Any:
    raise ValueError(f"non-finite number {token}")


def _finite_float(token: str) -> float:
    # An overflowing literal such as ``1e999`` never reaches ``parse_constant``.
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite number {token}")
    return value


def _new_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    arguments = json.dumps(args, ensure_ascii=False)
    # Refuses a lone surrogate: it must not reach a client, a tool or the next
    # upstream request.
    arguments.encode("utf-8")
    return {
        "id": "call_" + secrets.token_hex(12),
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _call_pairs(doc: Any, variant: str) -> list[tuple[Any, Any]] | None:
    """``(name, arguments)`` pairs, or ``None`` when the document has another shape."""
    if variant == "invoke":
        if isinstance(doc, dict) and set(doc) == {"name", "arguments"}:
            return [(doc["name"], doc["arguments"])]
        return None
    if not isinstance(doc, list) or not 1 <= len(doc) <= _MAX_CALLS:
        return None
    if not all(isinstance(item, dict) and len(item) == 1 for item in doc):
        return None
    return [pair for item in doc for pair in item.items()]


def parse_native_tool_calls(
    text: str, *, dialect: str, offered: frozenset[str], parallel: bool = True
) -> NativeParse:
    """Read the native markup of one complete reply. Returns for every string."""
    hit = find_marker(text, final=True) if dialect == DIALECT_APERTUS else None
    if hit is None:
        return NativeParse("none", text)
    at, marker, _ = hit
    payload = text[at:]
    variant = "tools_prefix" if marker == PREFIX else "invoke"

    def out(outcome: str, calls: tuple[dict[str, Any], ...] = ()) -> NativeParse:
        return NativeParse(outcome, text[:at], calls, variant, payload)

    if len(payload) > MAX_PAYLOAD_CHARS:
        return out("too_large")
    body = payload[len(marker) :].strip(_JSON_WS)
    if variant == "invoke":
        if not body.endswith(_INVOKE_CLOSE):
            return out("unterminated")
        body = body[: -len(_INVOKE_CLOSE)].strip(_JSON_WS)
    try:
        doc = json.loads(
            body,
            object_pairs_hook=_unique_members,
            parse_constant=_refuse_constant,
            parse_float=_finite_float,
        )
        pairs = _call_pairs(doc, variant)
        if pairs is None or not all(
            isinstance(name, str) and name and isinstance(args, dict)
            for name, args in pairs
        ):
            return out("bad_shape")
        if len(pairs) > 1 and not parallel:
            return out("bad_shape")
        if any(name not in offered for name, _ in pairs):
            return out("unknown_tool")
        return out("parsed", tuple(_new_call(name, args) for name, args in pairs))
    except _ShapeError:
        return out("bad_shape")
    except (ValueError, RecursionError):  # deep nesting is not a ValueError
        return out("malformed_json")
