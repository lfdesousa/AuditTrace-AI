"""Validate the caller's request and build the body sent upstream (IMAGES-AUDITED 4.2).

Every refusal is an ``ImagesError`` ``images_bad_request`` (400) with FIXED text: the
prompt, the size and any other caller value are never echoed into the answer or the audit
detail (an over-long prompt is stored as its length and sha256 only, S4).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from audittrace.config import Settings
from audittrace.services.images.errors import ImagesError

#: The one ``response_format`` the gateway can hash. An absent value is set to it (S9).
B64 = "b64_json"


def _bad(message: str, *, param: str, detail: str | None = None) -> ImagesError:
    return ImagesError(
        "images_bad_request",
        400,
        message,
        error_detail=detail,
        param=param,
    )


def unreadable_body() -> ImagesError:
    return _bad("The request body is not valid JSON.", param="body")


def unencodable_body() -> ImagesError:
    return _bad(
        "The request body holds text that cannot be stored (a lone surrogate or a NUL character).",
        param="body",
        detail="a string in the body cannot be stored (lone surrogate or NUL)",
    )


#: The longest project tag stored on a row. ``interactions.project`` carries a btree index
#: (migration 002) whose entries cannot exceed about 2700 bytes; 255 characters are at most
#: 1020 bytes in UTF-8, safely below, and match the 255 of the session and message ids.
PROJECT_MAX_CHARS = 255


def over_long_project(header: str | None, payload: Any) -> ImagesError | None:
    """An ``images_bad_request`` when the project tag from ANY of its three sources (the
    ``X-Project`` header, ``metadata.project``, the body ``project``) is longer than
    :data:`PROJECT_MAX_CHARS` after stripping, else ``None``. All three are checked, not
    only the one that wins the precedence, so the rule never depends on which source is
    read. The refusal text is fixed: the value is never echoed."""
    candidates: list[Any] = [header]
    if isinstance(payload, dict):
        metadata = payload.get("metadata")
        if isinstance(metadata, dict):
            candidates.append(metadata.get("project"))
        candidates.append(payload.get("project"))
    for value in candidates:
        if isinstance(value, str) and len(value.strip()) > PROJECT_MAX_CHARS:
            return _bad(
                f"The project tag is longer than the {PROJECT_MAX_CHARS} characters "
                "this deployment accepts.",
                param="project",
                detail=f"the project tag is longer than {PROJECT_MAX_CHARS} characters",
            )
    return None


def has_nul(text: str) -> bool:
    """True when ``text`` holds a NUL character, which Postgres cannot store in text."""
    return "\x00" in text


def encodable(payload: Any) -> bool:
    """True when every string of ``payload`` (keys included) can be stored on a row and
    forwarded upstream: it encodes as UTF-8 and holds no NUL. A lone surrogate
    (``"\\ud800"``) and a NUL (``"\\u0000"``) are valid JSON but Postgres or UTF-8 refuses
    them; any failure of the probe itself counts as not encodable."""
    try:
        json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except Exception:  # noqa: BLE001 - UnicodeEncodeError, RecursionError, ValueError
        return False
    return not _holds_nul(payload)


def _holds_nul(payload: Any) -> bool:
    """True when any string value or dict key of ``payload`` holds a NUL. Iterative with an
    explicit stack (no recursion); each node is visited once, so the walk is linear in the
    already-parsed payload. Falsifiable: a walk that skips keys or nested lists passes
    a NUL through."""
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if has_nul(node):
                return True
        elif isinstance(node, dict):
            for key, value in node.items():
                stack.append(key)
                stack.append(value)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


def model_of(payload: Any) -> str:
    """The requested model as text (``""`` when absent or not text)."""
    model = payload.get("model") if isinstance(payload, dict) else None
    return model if isinstance(model, str) else ""


def question_of(payload: Any, settings: Settings) -> str:
    """What the row stores as ``question``: the prompt when it is text within the cap,
    else ``""`` (an over-long or non-text prompt is never stored)."""
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    if isinstance(prompt, str) and len(prompt) <= settings.images_max_prompt_chars:
        return prompt
    return ""


def prompt_over_cap(payload: Any, settings: Settings) -> bool:
    """True when the prompt is text longer than the cap: the one prompt the row never
    stores (its length and sha256 go in the detail instead, S4)."""
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    return isinstance(prompt, str) and len(prompt) > settings.images_max_prompt_chars


def validate(payload: Any, settings: Settings) -> None:
    """Raise ``images_bad_request`` unless the request is one this deployment serves."""
    if not isinstance(payload, dict):
        raise _bad("The request body must be a JSON object.", param="body")
    if not model_of(payload):
        raise _bad("'model' is required and must be a string.", param="model")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        raise _bad(
            "'prompt' is required and must be a non-empty string.", param="prompt"
        )
    if len(prompt) > settings.images_max_prompt_chars:
        raise _bad(
            f"'prompt' is longer than the {settings.images_max_prompt_chars} "
            "characters this deployment accepts.",
            param="prompt",
            detail=json.dumps(
                {
                    "prompt_chars": len(prompt),
                    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    if "n" in payload:
        n = payload["n"]
        if (
            not isinstance(n, int)
            or isinstance(n, bool)
            or not 1 <= n <= settings.images_max_n
        ):
            raise _bad(
                f"'n' must be an integer from 1 to {settings.images_max_n}.", param="n"
            )
    if "size" in payload and payload["size"] not in settings.images_allowed_sizes:
        raise _bad(
            "'size' is not one of the sizes this deployment accepts: "
            + ", ".join(settings.images_allowed_sizes)
            + ".",
            param="size",
        )
    if payload.get("response_format", B64) != B64:
        raise _bad(
            f"'response_format' other than '{B64}' is not supported: this gateway "
            "records every image by its hash and does not fetch URLs.",
            param="response_format",
        )


def pseudonym(sub: str) -> str:
    """Stable, non-reversible id of the caller for the provider's ``user`` field."""
    return hashlib.sha256(sub.encode()).hexdigest()[:16]


def upstream_body(
    payload: dict[str, Any], settings: Settings, sub: str
) -> dict[str, Any]:
    """The validated request, forwarded with unknown fields kept (ADR-024 spirit), except
    that ``response_format`` is ``b64_json``, ``size`` defaults to the first allowed size
    and ``user`` is the pseudonym of ``sub`` (never the raw ``sub`` or any email)."""
    body = dict(payload)
    body["response_format"] = B64
    if "size" not in body and settings.images_allowed_sizes:
        body["size"] = settings.images_allowed_sizes[0]
    body["user"] = pseudonym(sub)
    return body
