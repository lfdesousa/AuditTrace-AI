"""The pilot cap: how many images already hold, or may still hold, an object."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, text

from audittrace.db.models import ImageItem

LIVE_STATES: frozenset[str] = frozenset({"pending_scan", "stored"})


async def count_live(session: Any, tier: str, owner_user_id: str) -> int:
    """Lock the scope of the count for this transaction, then count.

    The corpus is one count; private is per owner. On PostgreSQL an advisory lock
    (``pg_advisory_xact_lock``) is held until the caller commits, so two intakes
    cannot both see the same free places.
    """
    scope = "corpus" if tier == "corpus" else f"private:{owner_user_id}"
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:scope))"),
            {"scope": f"image_ingest:{scope}"},
        )
    query = select(func.count()).select_from(ImageItem)
    query = query.where(
        ImageItem.tier == tier,
        ImageItem.state.in_(sorted(LIVE_STATES)),
        ImageItem.deleted_at_ms.is_(None),
    )
    if tier != "corpus":
        query = query.where(ImageItem.owner_user_id == owner_user_id)
    return int((await session.execute(query)).scalar_one())
