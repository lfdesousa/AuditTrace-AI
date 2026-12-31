"""``GET /memory/images/{image_id}``: the owner's view of one image row."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Security
from sqlalchemy import select

from audittrace.auth import require_user, validate_jwt
from audittrace.db.models import ImageItem
from audittrace.dependencies import get_postgres_factory
from audittrace.identity import UserContext
from audittrace.services.memory_audit import schedule_read_audit

router = APIRouter()

_FIELDS = (
    "tier",
    "state",
    "refusal_code",
    "sha256_original",
    "sha256_clean",
    "sha256_thumbnail",
    "phash",
    "detected_format",
    "clean_format",
    "width",
    "height",
    "bytes_original",
    "bytes_clean",
    "trace_id",
    "created_at_ms",
    "modified_at_ms",
)


@router.get("/images/{image_id}", response_model=None)
async def get_image(
    image_id: str,
    background_tasks: BackgroundTasks,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=[]),
    user: UserContext = Depends(require_user),
) -> dict[str, Any]:
    """The row of one of the caller's own images. Anyone else, and an unknown id,
    get the same 404. No object location is served."""
    query = select(ImageItem).where(
        ImageItem.id == image_id,
        ImageItem.owner_user_id == user.user_id,
        ImageItem.deleted_at_ms.is_(None),
    )
    async with get_postgres_factory().get_session_factory()() as session:
        row = (await session.execute(query)).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="image not found")
        body = {name: getattr(row, name) for name in _FIELDS}
        body["image_id"] = row.id
        body["warnings"] = json.loads(row.warnings) if row.warnings else []
    schedule_read_audit(
        background_tasks,
        user=user,
        op="read",
        layer="images",
        key=image_id,
        tier=body["tier"],
        detail_extra={"endpoint": "image_read"},
    )
    return body
