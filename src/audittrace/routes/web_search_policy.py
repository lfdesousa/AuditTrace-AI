"""``PUT /system/web-search/read-policy``: the operator's way to change what a web search may
read (ADDENDUM-1 section 4, operator rulings of 2026-12-15).

The policy is a FILE in the shared bucket. The order of one request (ADDENDUM-3 and its
delta-1): validate the candidate document with the schema the reader uses, read the policy
in force (``old``), write ONE ``policy_change`` row that records the REQUEST, and only when
that row is stored store the canonical JSON and reset the reader (so the next search sees it
at once on this replica; the others follow within the refresh period). An invalid document is
a 400, stores nothing and leaves a failed row. Scope: ``audittrace:admin`` only. Never routed
through the BFF.

Reading rule: a ``policy_change`` row of this route (``web_search.kind`` is
``"policy_change"``) with ``status = success`` proves that the caller asked for that document
and that the server recorded the request before it applied anything. That the policy took
effect is proven by a later search row whose ``policy.sha256`` equals ``requested.sha256``,
or by the object in the bucket. A failed row of the same kind is read by its
``failure_class``: ``web_search_engine_not_supported`` says the document was refused before
anything was stored; ``web_search_policy_not_recorded`` and ``web_search_policy_store_failed``
say the request was not recorded or the store did not confirm it.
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
from audittrace.config import get_settings
from audittrace.identity import UserContext
from audittrace.routes._message_id_bind import bound_message_id
from audittrace.routes.chat import _openai_error_body, _persist_interaction
from audittrace.routes.memory_scan import EVENT_CLASS_POLICY_CHANGE
from audittrace.services.runtime_config import store
from audittrace.services.web_search import policy

logger = logging.getLogger(__name__)

router = APIRouter()

INVALID = "web_search_policy_invalid"
NOT_RECORDED = "web_search_policy_not_recorded"
STORE_FAILED = "web_search_policy_store_failed"
#: The closed set of ``failure_class`` values this route writes (String(32) column).
ENGINE_NOT_SUPPORTED = "web_search_engine_not_supported"
FAILURE_CLASSES = frozenset({INVALID, NOT_RECORDED, STORE_FAILED, ENGINE_NOT_SUPPORTED})
_MESSAGES = {
    NOT_RECORDED: "The read policy change could not be recorded, so it was not applied.",
    STORE_FAILED: (
        "The read policy change was recorded, but the store did not confirm it. "
        "Read the policy in force before you retry."
    ),
}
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


async def _failed_row(
    user: UserContext,
    started: float,
    question: str,
    failure_class: str,
    error_detail: str,
    requested: dict[str, str],
) -> None:
    """The failed row of a request: names the document asked for, never holds it."""
    await _row(
        user,
        started,
        question=question,
        failure_class=failure_class,
        error_detail=error_detail,
        record={
            "version": _RECORD_VERSION,
            "kind": "policy_change",
            "requested": requested,
        },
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


def _engine_message(ceiling: tuple[str, ...]) -> str:
    if not ceiling:
        return "Engine selection is not supported by the search provider of this deployment."
    return (
        "The read policy names a search engine this deployment does not allow. "
        "Allowed engines: " + ", ".join(sorted(ceiling)) + "."
    )


def _engine_not_supported(ceiling: tuple[str, ...]) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content=_openai_error_body(
            _engine_message(ceiling),
            ENGINE_NOT_SUPPORTED,
            type_="invalid_request_error",
            param="engines",
            status=400,
        ),
    )


def _unavailable(code: str) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content=_openai_error_body(
            _MESSAGES[code], code, type_="api_error", param=None, status=503
        ),
    )


@router.put("/web-search/read-policy", response_model=None)
async def put_read_policy(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Replace the read policy. 200 ``{outcome, sha256, etag, previous_sha256}``; 400 for a
    document that is not valid or that names a search engine outside the deployment's
    ceiling (``web_search_engine_not_supported``); 403 without ``audittrace:admin``; 503
    when the change could not be recorded (nothing is applied) or the store did not
    confirm it.

    The ``policy_change`` row of this route is written BEFORE the policy is stored and
    records the request: ``status = success`` means the request was recorded. The policy in
    force is the one named by ``policy.sha256`` of later search rows. A failed row of the
    same kind is read by its ``failure_class``: ``web_search_engine_not_supported`` says the
    document was refused before anything was stored; ``web_search_policy_not_recorded`` and
    ``web_search_policy_store_failed`` say the request was not recorded or the store did not
    confirm it."""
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
        sha = hashlib.sha256(data).hexdigest()
        requested = {"outcome": candidate.outcome, "sha256": sha}
        ceiling = get_settings().web_search_engines
        if candidate.engines is not None and not set(candidate.engines) <= set(ceiling):
            await _failed_row(
                user,
                started,
                "read policy change refused",
                ENGINE_NOT_SUPPORTED,
                "the document names an engine outside the ceiling",
                requested,
            )
            return _engine_not_supported(ceiling)
        old = await policy.current(fresh=True)  # not this replica's cached read
        who = {"user_id": user.user_id, "trace_id": telemetry.current_trace_id_hex()}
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
                "requested": requested,
                "document": body,
            },
        )
        if stored is None:
            logger.error("read policy change not recorded; nothing applied", extra=who)
            await _failed_row(
                user,
                started,
                "read policy change not recorded",
                NOT_RECORDED,
                "the policy_change row was not stored; nothing was applied",
                requested,
            )
            return _unavailable(NOT_RECORDED)
        try:
            etag = await asyncio.to_thread(store.write_object, policy.BUCKET_KEY, data)
        except Exception:  # noqa: BLE001 - any store failure: the stored state is unknown
            policy.READER.reset()
            # message and stack go to the logger, never into the answer or a row
            logger.exception(
                "read policy change recorded but not confirmed by the store", extra=who
            )
            await _failed_row(
                user,
                started,
                "read policy change not confirmed",
                STORE_FAILED,
                "the object store did not confirm the write",
                requested,
            )
            return _unavailable(STORE_FAILED)
        policy.READER.reset()
        logger.info(
            "read policy changed",
            extra={
                **who,
                "old_outcome": old.outcome,
                "new_outcome": candidate.outcome,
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
