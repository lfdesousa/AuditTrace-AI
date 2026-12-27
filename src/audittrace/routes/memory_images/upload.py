"""``POST /memory/images``: a bulk image intake, one answer item per file."""

from __future__ import annotations

from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Security,
    UploadFile,
)
from fastapi.responses import JSONResponse

from audittrace.auth import require_user, validate_jwt
from audittrace.config import get_settings
from audittrace.dependencies import get_postgres_factory
from audittrace.identity import UserContext
from audittrace.routes.memory_images.storage import put_original
from audittrace.services.image_ingest import intake, policy, readiness
from audittrace.services.image_ingest.audit_not_stored import AuditNotStoredError

router = APIRouter()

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


def _refusal(status: int, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"code": code, "message": _MESSAGES[code]}
    )


def _require_scope(user: UserContext, tier: str) -> None:
    required = TIER_SCOPES[tier]
    if user.is_admin or "audittrace:admin" in user.scopes or required in user.scopes:
        return
    raise HTTPException(
        status_code=403, detail=f"Required scope: {required} (or audittrace:admin)"
    )


def _status(items: list[dict[str, Any]]) -> int:
    if any(item["status"] == "pending_scan" for item in items):
        return 202
    return 503 if any(item["status"] == "failed" for item in items) else 422


@router.post("/images", response_model=None, status_code=202)
async def upload_images(
    request: Request,
    files: list[UploadFile] = File(..., description="1 to 20 image files"),
    tier: str = Query("private", description="'private' (default) or 'corpus'"),
    _auth: dict[str, Any] = Security(validate_jwt, scopes=[]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Accept images for scanning. 202 ``{items:[...]}`` when at least one file is
    accepted, 422 with the same body when every file is refused, 403 naming the
    scope of the tier, 413 above the file count, 503 when the intake is not enabled
    or no scanner takes image work. No file name is stored or echoed."""
    if tier not in TIERS:
        raise HTTPException(
            status_code=400, detail="tier must be 'private' or 'corpus'"
        )
    _require_scope(user, tier)
    in_force = await policy.current()
    if not in_force.enabled:
        return _refusal(503, "image_ingest_disabled")
    settings = get_settings()
    if len(files) > settings.image_ingest_max_files:
        return _refusal(413, "image_too_many_files")
    if await readiness.image_queue_consumers() < 1:
        return _refusal(503, "image_pipeline_unavailable")
    try:
        items = await intake.admit(
            files,
            tier=tier,
            user_id=user.user_id,
            policy=in_force,
            settings=settings,
            session_factory=get_postgres_factory().get_session_factory(),
            put_original=put_original,
            queue=getattr(request.app.state, "scan_queue", None),
        )
    except AuditNotStoredError:
        return _refusal(503, "image_pipeline_unavailable")
    status = _status(items)
    content: dict[str, Any] = {"items": items}
    if status == 503:
        content["code"] = "image_pipeline_unavailable"
    return JSONResponse(status_code=status, content=content)
