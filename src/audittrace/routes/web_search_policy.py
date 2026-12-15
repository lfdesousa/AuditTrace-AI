"""``PUT /system/web-search/read-policy``: the operator's way to change what a web search may
read (ADDENDUM-1 section 4, operator rulings of 2026-12-15).

The policy is a FILE in the shared bucket; this route validates a candidate document with
the same schema the reader uses, stores the canonical JSON, resets the reader (so the next
search sees it at once on this replica; the others follow within the refresh period) and
leaves ONE ``policy_change`` row holding the old and the new policy. An invalid document is a
400, stores nothing and leaves a failed row. Scope: ``audittrace:admin`` only. Never routed
through the BFF.
"""

from __future__ import annotations

import asyncio
import contextlib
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
from audittrace.routes._message_id_bind import bound_message_id
from audittrace.routes.chat import _openai_error_body, _persist_interaction
from audittrace.routes.memory_scan import EVENT_CLASS_POLICY_CHANGE
from audittrace.services.runtime_config import store
from audittrace.services.web_search import policy

logger = logging.getLogger(__name__)

router = APIRouter()

INVALID = "web_search_policy_invalid"
_SOURCE = "admin"
_PROJECT = "default"
_RECORD_VERSION = 1
_VALID_OUTCOMES = frozenset({"all", "listed", "none", "off"})


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


async def _row(
    user: UserContext,
    started: float,
    *,
    question: str,
    failure_class: str | None,
    error_detail: str | None,
    record: dict[str, Any] | None,
) -> int | None:
    return await _persist_interaction(
        _PROJECT,
        _SOURCE,
        question,
        "",
        0,
        0,
        None,
        "",
        user.user_id,
        status="failed" if failure_class else "success",
        failure_class=failure_class,
        error_detail=error_detail,
        duration_ms=int((time.perf_counter() - started) * 1000),
        event_class=EVENT_CLASS_POLICY_CHANGE,
        web_search=None if record is None else _canonical(record),
    )


def _invalid() -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content=_openai_error_body(
            "The read policy document is not valid.",
            INVALID,
            type_="invalid_request_error",
            param="body",
            status=400,
        ),
    )


@router.put("/web-search/read-policy", response_model=None)
async def put_read_policy(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Replace the read policy. 200 ``{outcome, sha256, etag, previous_sha256}``; 400 for a
    document that is not valid; 403 without ``audittrace:admin``."""
    # An operator write names its caller: no bearer token is 401 even where the
    # deployment runs without JWT enforcement (the sentinel identity never writes policy).
    if not request.headers.get("authorization"):
        raise HTTPException(status_code=401, detail="Authentication required")
    if not (user.is_admin or "audittrace:admin" in user.scopes):
        raise HTTPException(status_code=403, detail="Required scope: audittrace:admin")
    started = time.perf_counter()
    with contextlib.ExitStack() as scope:
        scope.enter_context(bound_message_id(None))
        try:
            body: Any = await request.json()
        except ValueError:
            body = None
        data = _canonical(body).encode("utf-8")
        candidate = policy.parse_policy(data, etag=None)
        valid = candidate.outcome in _VALID_OUTCOMES
        if not valid:
            await _row(
                user,
                started,
                question="read policy change refused",
                failure_class=INVALID,
                error_detail="the document failed the read policy schema",
                record=None,
            )
            return _invalid()
        old = await policy.current()
        etag = await asyncio.to_thread(store.write_object, policy.BUCKET_KEY, data)
        policy.READER.reset()
        sha = hashlib.sha256(data).hexdigest()
        stored = await _row(
            user,
            started,
            question="read policy change",
            failure_class=None,
            error_detail=None,
            record={
                "version": _RECORD_VERSION,
                "kind": "policy_change",
                "old": {"outcome": old.outcome, "sha256": old.sha256},
                "new": {"outcome": candidate.outcome, "sha256": sha, "etag": etag},
                "document": body,
            },
        )
        logger.info(
            "read policy changed",
            extra={
                "user_id": user.user_id,
                "trace_id": telemetry.current_trace_id_hex(),
                "old_outcome": old.outcome,
                "new_outcome": candidate.outcome,
                "recorded": stored is not None,
            },
        )
    return JSONResponse(
        {
            "outcome": candidate.outcome,
            "sha256": sha,
            "etag": etag,
            "previous_sha256": old.sha256,
        }
    )
