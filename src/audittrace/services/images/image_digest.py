"""One generated image, named by what it is (pure; never holds the bytes)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

_PNG = b"\x89PNG\r\n\x1a\n"


def sniff_mime(data: bytes) -> str | None:
    """MIME type from the MAGIC BYTES (JPEG, PNG, WebP); ``None`` for anything else.

    The declared type of an upstream is never trusted: the audit row names what the
    bytes are.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(_PNG):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True, slots=True)
class ImageDigest:
    """Position, MIME type, decoded size and SHA-256 of one image."""

    index: int
    mime: str
    size: int
    sha256: str

    @classmethod
    def of(cls, index: int, data: bytes, mime: str) -> ImageDigest:
        return cls(index, mime, len(data), hashlib.sha256(data).hexdigest())

    def as_record(self) -> dict[str, int | str]:
        """The ``output_media`` entry (ADDENDUM-1 B.1: ``bytes`` is the decoded size)."""
        return {
            "index": self.index,
            "mime": self.mime,
            "bytes": self.size,
            "sha256": self.sha256,
        }
