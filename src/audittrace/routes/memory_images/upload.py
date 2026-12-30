"""``POST /memory/images``: a bulk image intake, one answer item per file."""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from audittrace.auth import require_user, validate_jwt
from audittrace.config import get_settings
from audittrace.dependencies import get_postgres_factory
from audittrace.identity import UserContext
from audittrace.image_body_refusal import mark_handler_entered
from audittrace.routes.memory_images.auth_first import AuthFirstRoute
from audittrace.routes.memory_images.body import http_error, read_body
from audittrace.services.image_ingest import (
    audit_row,
    failure_classes,
    intake,
    policy,
    readiness,
)
from audittrace.services.image_ingest.audit_not_stored import AuditNotStoredError
from audittrace.services.image_ingest.body_error import BodyError
from audittrace.services.image_ingest.intake_items import log_ids

logger = logging.getLogger(__name__)

router = APIRouter(route_class=AuthFirstRoute)

TIERS = ("private", "corpus")
#: The one scope each tier asks for.
TIER_SCOPES = {
    "private": "memory:upload:write",
    "corpus": "memory:corpus:images:write",
}
_MESSAGES = {
    "image_ingest_disabled": "Image upload is not enabled on this deployment.",
    "image_pipeline_unavailable": "The image pipeline is not available. Try again later.",
    "image_too_many_files": "Too many files in one request.",
}
_BAD_TIER = "tier must be 'private' or 'corpus'"
#: The body is read by the handler, so the schema is declared by hand.
_REQUEST_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["files"],
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "contentMediaType": "application/octet-stream",
                        },
                        "title": "Files",
                        "description": "1 to 20 image files",
                    }
                },
            }
        }
    },
}


def _refusal(status: int, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"code": code, "message": _MESSAGES[code]}
    )


async def _recorded(user: UserContext, failure: str) -> bool:
    """One row for a refusal of the whole request; False when it cannot be stored."""
    stored = await audit_row.write_row(
        user.user_id,
        question=f"image intake refused {failure}",
        failure_code=failure,
    )
    if not stored:
        logger.error("image_ingest.audit_not_stored", extra=log_ids(user.user_id, None))
    return stored


async def _refused(
    request: Request, user: UserContext, status: int, code: str
) -> JSONResponse:
    """Refuse the request once its row is stored; otherwise 503."""
    mark_handler_entered(request)
    if not await _recorded(user, code):
        return _refusal(503, "image_pipeline_unavailable")
    return _refusal(status, code)


async def _reject(
    request: Request, user: UserContext, status: int, failure: str, detail: str
) -> JSONResponse:
    """Raise the refusal of a bad tier or a missing scope after its row; 503 when
    the row cannot be stored."""
    mark_handler_entered(request)
    if not await _recorded(user, failure):
        return _refusal(503, "image_pipeline_unavailable")
    raise HTTPException(status_code=status, detail=detail)


async def _check_tier_and_scope(
    request: Request, user: UserContext, tier: str
) -> JSONResponse | None:
    """None when both are fine."""
    if tier not in TIERS:
        return await _reject(request, user, 400, failure_classes.BAD_TIER, _BAD_TIER)
    required = TIER_SCOPES[tier]
    if user.is_admin or "audittrace:admin" in user.scopes or required in user.scopes:
        return None
    return await _reject(
        request,
        user,
        403,
        failure_classes.SCOPE_MISSING,
        f"Required scope: {required} (or audittrace:admin)",
    )


def _status(items: list[dict[str, Any]]) -> int:
    if any(item["status"] == "pending_scan" for item in items):
        return 202
    return 503 if any(item["status"] == "failed" for item in items) else 422


@router.post(
    "/images",
    response_model=None,
    status_code=202,
    openapi_extra={"requestBody": _REQUEST_BODY},
)
async def upload_images(
    request: Request,
    tier: str = Query("private", description="'private' (default) or 'corpus'"),
    _auth: dict[str, Any] = Security(validate_jwt, scopes=[]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Accept images for scanning. 202 ``{items:[...]}`` when at least one file is
    accepted, 422 with the same body when every file is refused, 403 naming the
    scope of the tier, 413 above the file count, 503 when the intake is not enabled
    or no scanner takes image work. No file name is stored or echoed."""
    refusal = await _check_tier_and_scope(request, user, tier)
    if refusal is not None:
        return refusal
    in_force = await policy.current()
    if not in_force.enabled:
        return await _refused(request, user, 503, "image_ingest_disabled")
    if await readiness.image_queue_consumers() < 1:
        return await _refused(request, user, 503, "image_pipeline_unavailable")
    # every staged write is on this stack: whatever leaves it uncommitted aborts
    async with contextlib.AsyncExitStack() as staged_files:
        try:
            files = await read_body(
                request,
                user_id=user.user_id,
                policy=in_force,
                staged_files=staged_files,
            )
        except BodyError as refused:
            if refused.reason == "too_many_files":
                return await _refused(request, user, 413, "image_too_many_files")
            raise http_error(refused) from None
        except ClientDisconnect:
            raise HTTPException(
                status_code=400, detail="There was an error parsing the body"
            ) from None
        mark_handler_entered(request)  # the body was read to its end
        try:
            items = await intake.admit(
                files,
                tier=tier,
                user_id=user.user_id,
                policy=in_force,
                settings=get_settings(),
                session_factory=get_postgres_factory().get_session_factory(),
                queue=getattr(request.app.state, "scan_queue", None),
            )
        except AuditNotStoredError:
            return _refusal(503, "image_pipeline_unavailable")
    status = _status(items)
    content: dict[str, Any] = {"items": items}
    if status == 503:
        content["code"] = "image_pipeline_unavailable"
    return JSONResponse(status_code=status, content=content)
