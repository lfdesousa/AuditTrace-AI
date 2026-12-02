"""Digest the 2xx body of an image upstream (pure; CPU-bound: run it off the event loop).

The base64 decode and SHA-256 of up to ``images_max_response_bytes`` take milliseconds to
seconds; the route calls :func:`digest_response` through ``asyncio.to_thread`` so
``/health`` stays served (PYTHON-ENGINEERING section 3).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from audittrace.media.digest import _decode
from audittrace.services.images.errors import ImagesError
from audittrace.services.images.image_digest import ImageDigest, sniff_mime
from audittrace.services.images.request import has_nul


def _bad_body(reason: str) -> ImagesError:
    return ImagesError(
        "images_bad_upstream_body",
        502,
        "The image upstream answered with a body this gateway cannot use.",
        error_detail=reason,
    )


@dataclass(frozen=True, slots=True)
class ResponseDigest:
    images: tuple[ImageDigest, ...]
    revised_prompt: str
    prompt_tokens: int
    completion_tokens: int


def _count(usage: Any, *names: str) -> int:
    if isinstance(usage, dict):
        for name in names:
            value = usage.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
    return 0


def digest_response(body: bytes) -> ResponseDigest:
    """Name every image of an OpenAI-shaped ``{"data": [{"b64_json": ...}]}`` body.

    Anything else (not JSON, no ``data`` list, an item without ``b64_json``, base64 that
    is not exact, bytes that are none of JPEG / PNG / WebP) raises ``ImagesError``
    ``images_bad_upstream_body``: an image the audit row cannot name is never relayed.
    """
    try:
        parsed = json.loads(body)
    except Exception:  # noqa: BLE001 - any parse failure (RecursionError too) is a bad body
        raise _bad_body("body is not JSON") from None
    data = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(data, list) or not data:
        raise _bad_body("body has no data list")
    images: list[ImageDigest] = []
    revised: list[str] = []
    for index, item in enumerate(data):
        payload = item.get("b64_json") if isinstance(item, dict) else None
        if not isinstance(payload, str) or not payload:
            raise _bad_body(f"data[{index}] has no b64_json")
        raw = _decode(payload)
        mime = sniff_mime(raw) if raw else None
        if mime is None:
            raise _bad_body(f"data[{index}] is not a JPEG, PNG or WebP image")
        images.append(ImageDigest.of(index, raw, mime))
        text = item.get("revised_prompt")
        if isinstance(text, str) and text:
            revised.append(text)
    revised_prompt = "\n".join(revised)
    try:
        revised_prompt.encode("utf-8")
    except UnicodeError:
        raise _bad_body("revised_prompt cannot be stored as UTF-8") from None
    if has_nul(revised_prompt):
        raise _bad_body("revised_prompt holds a NUL character and cannot be stored")
    usage = parsed.get("usage")
    return ResponseDigest(
        tuple(images),
        revised_prompt,
        _count(usage, "prompt_tokens", "input_tokens"),
        _count(usage, "completion_tokens", "output_tokens"),
    )
