"""``GET`` and ``PUT /system/request-limits/policy``, and the BFF's read of what is in force.

The limits are a FILE in the shared bucket, read through the shared reader, on the pattern
of the image-ingest policy: one write validates the document with the schema the reader
uses, records a ``policy_change`` row (``kind`` = ``request_limits_policy_change``) and only
when that row is stored stores the file and resets the reader. ``audittrace:admin`` only.

``GET /system/request-limits/effective`` is not for people: it admits the one mesh peer
named by ``request_limits_reader`` (the BFF's SPIFFE identity) and carries no user token,
because the BFF asks for itself, before any user is known.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.responses import JSONResponse

from audittrace import telemetry
from audittrace.auth import require_user, validate_jwt
from audittrace.config import get_settings
from audittrace.identity import UserContext
from audittrace.mesh_peer import HEADER, peer_spiffe_id
from audittrace.routes.chat import _persist_interaction
from audittrace.routes.memory_scan import EVENT_CLASS_POLICY_CHANGE
from audittrace.services.request_limits import policy
from audittrace.services.request_limits.effective import EffectiveLimits
from audittrace.services.request_limits.schema import (
    RequestLimitsSchema,
    RequestLimitsSchemaError,
    reason_sentence,
)
from audittrace.services.runtime_config import store
from audittrace.services.runtime_config.errors import SchemaError

logger = logging.getLogger(__name__)

router = APIRouter()
effective_router = APIRouter()

EFFECTIVE_PATH = "/system/request-limits/effective"
_KIND = "request_limits_policy_change"
_INVALID = "request_limits_policy_invalid"
_NOT_RECORDED = "request_limits_policy_not_recorded"
_STORE_FAILED = "request_limits_policy_store_failed"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _answer(in_force: EffectiveLimits) -> dict[str, Any]:
    return {
        "outcome": in_force.outcome,
        "sha256": in_force.sha256,
        "limits": dataclasses.asdict(in_force.limits),
    }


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


def _refusal_message(exc: ValueError) -> str:
    """The sentence for a refused document, built from constants only: the text of ``exc``
    is for the log and never for the answer."""
    reason: str | None = "the body is not JSON"
    if isinstance(exc, RequestLimitsSchemaError):
        reason = reason_sentence(exc.code, exc.field)
    elif isinstance(exc, SchemaError):
        reason = None
    tail = "." if reason is None else f": {reason}."
    return f"The request-limits policy document is not valid{tail}"


def _require_admin(request: Request, user: UserContext) -> None:
    if not request.headers.get("authorization"):
        raise HTTPException(status_code=401, detail="Authentication required")
    if not (user.is_admin or "audittrace:admin" in user.scopes):
        raise HTTPException(status_code=403, detail="Required scope: audittrace:admin")


def require_reader(request: Request) -> None:
    """Admit the configured mesh peer only, on the exactly spelled path."""
    if request.scope.get("raw_path") != EFFECTIVE_PATH.encode():
        raise HTTPException(status_code=404, detail="Not Found")
    expected = get_settings().request_limits_reader
    if not expected or peer_spiffe_id(request.headers.get(HEADER)) != expected:
        logger.warning("request_limits.reader_refused")
        raise HTTPException(status_code=403, detail="Forbidden")


@effective_router.get(
    EFFECTIVE_PATH, response_model=None, dependencies=[Depends(require_reader)]
)
async def get_effective_request_limits() -> dict[str, Any]:
    """What is in force now: ``{outcome, sha256, limits}``. Numbers only."""
    return _answer(await policy.current())


@router.get("/request-limits/policy", response_model=None)
async def get_request_limits_policy(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> dict[str, Any]:
    """``{outcome, sha256, limits}``. Unless ``valid``: lower of last valid and default."""
    _require_admin(request, user)
    return _answer(await policy.current())


@router.put("/request-limits/policy", response_model=None)
async def put_request_limits_policy(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Replace the policy. 200 ``{outcome, sha256, etag, previous_sha256}``; 400 for a
    document that is not valid (nothing is stored); 403 without ``audittrace:admin``; 503
    when the change could not be recorded (nothing is applied) or the store did not
    confirm it."""
    _require_admin(request, user)
    started = time.perf_counter()
    try:
        body: Any = await request.json()
        RequestLimitsSchema().parse(body)
    except (ValueError, SchemaError) as exc:
        # the log filter stamps user_id and trace_id on the record
        logger.warning("request limits policy document refused", exc_info=exc)
        await _row(
            user,
            started,
            question="request limits policy change refused",
            failure_class=_INVALID,
            record=None,
        )
        return _error(400, _INVALID, _refusal_message(exc))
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
        question="request limits policy change",
        failure_class=None,
        record=record,
    )
    if stored is None:
        logger.error("request limits policy change not recorded", extra=who)
        await _row(
            user,
            started,
            question="request limits policy change not recorded",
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
        logger.exception("request limits policy store write failed", extra=who)
        await _row(
            user,
            started,
            question="request limits policy change not confirmed",
            failure_class=_STORE_FAILED,
            record={"version": 1, "kind": _KIND, "requested": requested},
        )
        return _error(
            503,
            _STORE_FAILED,
            "The change was recorded, but the store did not confirm it.",
        )
    policy.READER.reset()
    logger.info("request limits policy changed", extra=who)
    return JSONResponse(
        {
            "outcome": "valid",
            "sha256": requested["sha256"],
            "etag": etag,
            "previous_sha256": old.sha256,
        }
    )
