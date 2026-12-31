"""The request body of the intake, read piece by piece by the streaming reader.

The answers to a body that is not accepted are the ones the framework gave when it parsed
the body itself (same status and body), except that no text value is echoed.
"""

from __future__ import annotations

import contextlib
from typing import Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from python_multipart.multipart import parse_options_header

from audittrace.routes.memory_images.storage import staged_originals
from audittrace.services.image_ingest import stream_reader
from audittrace.services.image_ingest.body_error import BodyError
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.effective_policy import EffectivePolicy
from audittrace.services.request_limits import policy as request_limits

_LOC = ("body", "files")
_DETAILS = {
    "malformed": "Invalid multipart data.",
    "missing_boundary": "Missing boundary in multipart.",
}


async def _boundary(request: Request) -> bytes:
    """The boundary; a body that is not multipart has no files (it is read to its end)."""
    kind, params = parse_options_header(request.headers.get("content-type", ""))
    if kind != b"multipart/form-data":
        async for _ in request.stream():
            pass
        raise BodyError("missing")
    if b"boundary" not in params:
        raise BodyError("missing_boundary")
    return bytes(params[b"boundary"])


async def read_body(
    request: Request,
    *,
    user_id: str,
    policy: EffectivePolicy,
    staged_files: contextlib.AsyncExitStack,
) -> list[CheckedFile]:
    """Every file of the body, hashed and staged; raises :class:`BodyError`."""
    boundary = await _boundary(request)
    limits = request_limits.in_force()
    return await stream_reader.read_files(
        request.stream(),
        boundary,
        accepted=policy.accepted_formats,
        max_files=limits.image_max_files,
        max_file_bytes=limits.image_file_max_bytes,
        max_parts=limits.image_max_parts,
        stage=staged_originals(user_id),
        staged_files=staged_files,
    )


def http_error(refused: BodyError) -> HTTPException | RequestValidationError:
    """The answer to a refused body (the file count has its own, recorded, answer)."""
    if refused.reason in _DETAILS:
        return HTTPException(status_code=400, detail=_DETAILS[refused.reason])
    if refused.reason == "missing":
        error: dict[str, Any] = {
            "type": "missing",
            "loc": _LOC,
            "msg": "Field required",
            "input": None,
        }
    else:
        error = {
            "type": "value_error",
            "loc": (*_LOC, refused.position),
            "msg": "Value error, Expected UploadFile, received: <class 'str'>",
            "input": None,
            "ctx": {"error": {}},
        }
    return RequestValidationError([error])
