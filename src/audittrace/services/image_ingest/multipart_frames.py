"""The framing of a multipart body, fed piece by piece.

The parsing is python-multipart's push parser (the one Starlette drives). Added here:
a bound on the number of parts of ANY kind, counted inside the parser's own callback so
parsing stops at the part that is one too many, and the closing-line rule (after
``--boundary--`` the body may carry one CRLF and nothing else, however it was cut).
"""

from __future__ import annotations

from typing import Any

from python_multipart.multipart import MultipartParser

from audittrace.services.image_ingest.body_error import BodyError

#: ``("part", headers)``, ``("data", bytes)``, ``("end", None)``
Event = tuple[str, Any]
_ALLOWED_AFTER = (b"", b"\r", b"\r\n")


class MultipartFrames:
    """One body's frames. ``feed`` the pieces in order, then ``finish``."""

    def __init__(self, boundary: bytes, max_parts: int) -> None:
        self._closing = b"\r\n--" + boundary + b"--"
        self._keep = len(boundary) + 6
        self._tail = b"\r\n"  # a body may START with its closing line
        self._after = b""
        self._closed = False
        self._max_parts = max_parts
        self._parts = 0
        self._events: list[Event] = []
        self._name = bytearray()
        self._value = bytearray()
        self._headers: dict[str, str] = {}
        try:
            self._parser = MultipartParser(
                boundary,
                {
                    "on_part_begin": self._on_part_begin,
                    "on_header_field": lambda d, s, e: self._name.extend(d[s:e]),
                    "on_header_value": lambda d, s, e: self._value.extend(d[s:e]),
                    "on_header_end": self._on_header_end,
                    "on_headers_finished": self._on_headers_finished,
                    "on_part_data": lambda d, s, e: self._events.append(
                        ("data", d[s:e])
                    ),
                    "on_part_end": lambda: self._events.append(("end", None)),
                    "on_end": self._on_end,
                },
            )
        except ValueError as exc:
            raise BodyError("malformed") from exc
        self._ended_in_this_piece = False

    def _on_part_begin(self) -> None:
        self._parts += 1
        if self._parts > self._max_parts:
            raise BodyError("malformed")
        self._headers = {}

    def _on_header_end(self) -> None:
        name = bytes(self._name).decode("latin-1").lower()
        self._headers[name] = bytes(self._value).decode("latin-1")
        self._name.clear()
        self._value.clear()

    def _on_headers_finished(self) -> None:
        self._events.append(("part", self._headers))

    def _on_end(self) -> None:
        self._closed = self._ended_in_this_piece = True

    def feed(self, piece: bytes) -> list[Event]:
        """The events of ``piece``, in order."""
        if self._closed:
            self._after += piece
        try:
            self._parser.write(piece)
        except ValueError as exc:  # MultipartParseError is a ValueError
            raise BodyError("malformed") from exc
        if self._ended_in_this_piece:
            # the parser drops what follows the closing line inside the same piece
            self._ended_in_this_piece = False
            window = self._tail + piece
            at = window.find(self._closing)
            self._after = window[at + len(self._closing) :]
        if self._closed and self._after not in _ALLOWED_AFTER:
            raise BodyError("malformed")
        self._tail = (self._tail + piece[-self._keep :])[-self._keep :]
        events, self._events = self._events, []
        return events

    def finish(self) -> None:
        """The last piece was fed: the body reached its closing line."""
        if not self._closed or self._after == b"\r":
            raise BodyError("malformed")
