"""``GET`` and ``PUT /system/image-ingest/policy``: the operator's switches and caps.

The policy is a FILE in the shared bucket, read through the shared reader. One write
validates the document with the schema the reader uses, records a ``policy_change``
row (the request, in the ``web_search`` JSON column, ``kind`` =
``image_ingest_policy_change``) and only when that row is stored stores the file and
resets the reader. ``audittrace:admin`` only; never routed through the BFF.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import JSONResponse

from audittrace import telemetry
from audittrace.auth import require_user, validate_jwt
from audittrace.identity import UserContext
from audittrace.routes.chat import _persist_interaction
from audittrace.routes.memory_scan import EVENT_CLASS_POLICY_CHANGE
from audittrace.services.image_ingest import policy
from audittrace.services.runtime_config import store
from audittrace.services.runtime_config.errors import SchemaError

logger = logging.getLogger(__name__)

router = APIRouter()

_KIND = "image_ingest_policy_change"
_INVALID = "image_ingest_policy_invalid"
_NOT_RECORDED = "image_ingest_policy_not_recorded"
_STORE_FAILED = "image_ingest_policy_store_failed"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


async def _row(
    user: UserContext,
    started: float,
    *,
    question: str,
    failure_class: str | None,
    record: dict[str, Any] | None,
) -> int | None:
    return await _persist_interaction(
        "default",
        "admin",
        question,
        "",
        0,
        0,
        None,
        "",
        user.user_id,
        status="failed" if failure_class else "success",
        failure_class=failure_class,
        duration_ms=int((time.perf_counter() - started) * 1000),
        event_class=EVENT_CLASS_POLICY_CHANGE,
        web_search=None if record is None else _canonical(record),
    )


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message})


def _require_admin(request: Request, user: UserContext) -> None:
    """A policy write or read names its caller: no bearer token is 401 even without
    JWT enforcement."""
    if not request.headers.get("authorization"):
        raise HTTPException(status_code=401, detail="Authentication required")
    if not (user.is_admin or "audittrace:admin" in user.scopes):
        raise HTTPException(status_code=403, detail="Required scope: audittrace:admin")


@router.get("/image-ingest/policy", response_model=None)
async def get_image_ingest_policy(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> dict[str, Any]:
    """The policy in force: ``{outcome, sha256, enabled, accepted_formats,
    keep_original, corpus_max_items, private_max_items_per_owner}``."""
    _require_admin(request, user)
    in_force = await policy.current()
    return {
        "outcome": in_force.outcome,
        "sha256": in_force.sha256,
        "enabled": in_force.enabled,
        "accepted_formats": list(in_force.accepted_formats),
        "keep_original": in_force.keep_original,
        "corpus_max_items": in_force.corpus_max_items,
        "private_max_items_per_owner": in_force.private_max_items_per_owner,
    }


@router.put("/image-ingest/policy", response_model=None)
async def put_image_ingest_policy(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Replace the policy. 200 ``{outcome, sha256, etag, previous_sha256}``; 400 for a
    document that is not valid (nothing is stored); 403 without ``audittrace:admin``;
    503 when the change could not be recorded (nothing is applied) or the store did
    not confirm it."""
    _require_admin(request, user)
    started = time.perf_counter()
    try:
        body: Any = await request.json()
        policy.ImageIngestPolicySchema().parse(body)
    except (ValueError, SchemaError):
        await _row(
            user,
            started,
            question="image ingest policy change refused",
            failure_class=_INVALID,
            record=None,
        )
        return _error(400, _INVALID, "The image-ingest policy document is not valid.")
    data = _canonical(body).encode("utf-8")
    requested = {"sha256": hashlib.sha256(data).hexdigest()}
    old = await policy.current(fresh=True)  # not this replica's cached read
    who = {"user_id": user.user_id, "trace_id": telemetry.current_trace_id_hex()}
    record = {
        "version": 1,
        "kind": _KIND,
        "old": {"outcome": old.outcome, "sha256": old.sha256},
        "requested": requested,
        "document": body,
    }
    stored = await _row(
        user,
        started,
        question="image ingest policy change",
        failure_class=None,
        record=record,
    )
    if stored is None:
        logger.error("image ingest policy change not recorded", extra=who)
        await _row(
            user,
            started,
            question="image ingest policy change not recorded",
            failure_class=_NOT_RECORDED,
            record={"version": 1, "kind": _KIND, "requested": requested},
        )
        return _error(
            503, _NOT_RECORDED, "The policy change could not be recorded, not applied."
        )
    try:
        etag = await asyncio.to_thread(store.write_object, policy.POLICY_KEY, data)
    except Exception:  # noqa: BLE001 - any store failure: the stored state is unknown
        policy.READER.reset()
        logger.exception("image ingest policy store write failed", extra=who)
        await _row(
            user,
            started,
            question="image ingest policy change not confirmed",
            failure_class=_STORE_FAILED,
            record={"version": 1, "kind": _KIND, "requested": requested},
        )
        return _error(
            503,
            _STORE_FAILED,
            "The change was recorded, but the store did not confirm it.",
        )
    policy.READER.reset()
    logger.info("image ingest policy changed", extra=who)
    return JSONResponse(
        {
            "outcome": "valid",
            "sha256": requested["sha256"],
            "etag": etag,
            "previous_sha256": old.sha256,
        }
    )
