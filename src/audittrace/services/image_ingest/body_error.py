"""Why a request body of the image intake is not accepted."""

from __future__ import annotations

from typing import Literal

#: ``malformed``: not one well-formed multipart message that reached its closing line
#: (cut, bytes after it, too many parts). ``missing_boundary``: none in the content type.
#: ``not_a_file``: a ``files`` part that is not a file. ``missing``: no ``files`` part.
#: ``too_many_files``: one file part more than the request may carry.
Reason = Literal[
    "malformed", "missing_boundary", "not_a_file", "missing", "too_many_files"
]


class BodyError(Exception):
    """The body is refused; ``position`` is the index of a ``files`` part."""

    def __init__(self, reason: Reason, position: int = 0) -> None:
        super().__init__(reason)
        self.reason: Reason = reason
        self.position = position
