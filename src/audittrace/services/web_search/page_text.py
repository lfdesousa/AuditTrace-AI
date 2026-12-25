"""Text extraction and hashes of one fetched page (spec 6, 14).

Pure and synchronous: callers run :func:`digest_page` through ``asyncio.to_thread``. The
stdlib ``html.parser`` is used on purpose (no new dependency, no C parser on hostile input).
"""

from __future__ import annotations

import hashlib
from html.parser import HTMLParser

from audittrace.services.web_search.page_digest import PageDigest

_SKIPPED = frozenset({"script", "style", "noscript", "template", "svg", "head"})
_PLAIN = "text/plain"


class _Text(HTMLParser):
    """Collects the visible text: the content of ``_SKIPPED`` elements is dropped."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _charset(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "charset":
            return value.strip().strip("\"'") or "utf-8"
    return "utf-8"


def _decode(body: bytes, content_type: str) -> str:
    try:
        return body.decode(_charset(content_type), errors="replace")
    except LookupError:  # an unknown charset name
        return body.decode("utf-8", errors="replace")


def digest_page(body: bytes, content_type: str, excerpt_chars: int) -> PageDigest:
    """SHA-256 of the bytes kept, the whitespace-collapsed visible text cut to
    ``excerpt_chars``, and the SHA-256 of that excerpt."""
    text = _decode(body, content_type)
    if content_type.split(";")[0].strip().lower() != _PLAIN:
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = " ".join(parser.parts)
    excerpt = " ".join(text.split())[:excerpt_chars]
    return PageDigest(
        sha256=hashlib.sha256(body).hexdigest(),
        excerpt=excerpt,
        excerpt_sha256=hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
    )
