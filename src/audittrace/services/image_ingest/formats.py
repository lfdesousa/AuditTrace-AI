"""What the first bytes of a file say it is. Nothing is decoded."""

from __future__ import annotations

ACCEPTED_FORMATS_DEFAULT: tuple[str, ...] = ("jpeg", "png", "webp", "gif", "tiff")
KNOWN_KINDS: frozenset[str] = frozenset(
    {
        "jpeg",
        "png",
        "webp",
        "gif",
        "tiff",
        "heic",
        "avif",
        "bmp",
        "svg",
        "pdf",
        "zip",
        "psd",
        "postscript",
        "unknown",
    }
)
#: The claimed types that agree with a kind.
MIME_OF_KIND: dict[str, str] = {
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "tiff": "image/tiff",
}
_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"II*\x00", "tiff"),
    (b"MM\x00*", "tiff"),
    (b"BM", "bmp"),
    (b"%PDF", "pdf"),
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"8BPS", "psd"),
    (b"%!", "postscript"),
)
_HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1"})


def _bmff_kind(data: bytes) -> str | None:
    if data[4:8] != b"ftyp":
        return None
    brand = data[8:12]
    if brand in (b"avif", b"avis"):
        return "avif"
    return "heic" if brand in _HEIF_BRANDS else None


def sniff(data: bytes) -> str:
    """The kind named by the leading bytes (the caller passes at most 4096)."""
    for prefix, kind in _PREFIXES:
        if data.startswith(prefix):
            return kind
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    bmff = _bmff_kind(data)
    if bmff:
        return bmff
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith(b"<") and b"<svg" in head:
        return "svg"
    return "unknown"
