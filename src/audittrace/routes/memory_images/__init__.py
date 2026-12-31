"""``/memory/images``: the image intake and the owner's status read."""

from __future__ import annotations

from fastapi import APIRouter

from audittrace.routes.memory_images import read, upload

router = APIRouter()
router.include_router(upload.router)
router.include_router(read.router)
