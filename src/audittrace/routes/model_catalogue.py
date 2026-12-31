"""``GET`` and ``PUT /system/models/catalogue``: the operator's way to read and change which
models are offered (APERTUS-ENABLE-AND-SHOWCASE ADDENDUM-2 section 5, ADDENDUM-3 A1/A2).

The catalogue is a FILE in the shared bucket. The order of one ``PUT`` is the read
policy's: validate with the schema the reader uses, read the STORED document fresh (``old``),
write ONE ``policy_change`` row that records the REQUEST, and only when that row is stored
write the canonical JSON and put it in force here (:meth:`apply_written`, before the
answer; other replicas follow within the refresh period). Scope: ``audittrace:admin``
only. Never routed through the BFF. Both work in every state, including unavailable.

Reading rule, as for the read policy: a ``success`` row proves the request was recorded
before anything was applied; that it took effect is proven by a later chat row on the new
id, or by this ``GET`` answering ``requested.sha256``.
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
from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.model_catalogue.schema import (
    SCHEMA,
    Catalogue,
    UpstreamNotSupportedError,
)
from audittrace.services.request_limits import policy as request_limits
from audittrace.services.runtime_config import store
from audittrace.services.runtime_config.errors import SchemaError

logger = logging.getLogger(__name__)

router = APIRouter()

INVALID = "model_catalogue_invalid"
UPSTREAM_NOT_SUPPORTED = "model_upstream_not_supported"
NOT_RECORDED = "model_catalogue_not_recorded"
STORE_FAILED = "model_catalogue_store_failed"
#: The closed set of ``failure_class`` values this route writes (String(32) column).
FAILURE_CLASSES = frozenset(
    {INVALID, UPSTREAM_NOT_SUPPORTED, NOT_RECORDED, STORE_FAILED}
)
_MESSAGES = {
    INVALID: "The model catalogue document is not valid.",
    UPSTREAM_NOT_SUPPORTED: (
        "Setting an upstream per model is not supported: the model catalogue does not "
        "route. Remove the upstream key."
    ),
    NOT_RECORDED: "The model catalogue change could not be recorded, so it was not applied.",
    STORE_FAILED: (
        "The model catalogue change was recorded, but the store did not confirm it. "
        "Read the catalogue in force before you retry."
    ),
}
_SOURCE = "admin"
_PROJECT = "default"
_QUESTION = "model catalogue change"
_RECORD_VERSION = 1
_KIND = "model_catalogue_change"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _refusal(code: str, status: int) -> JSONResponse:
    client_error = status < 500
    return JSONResponse(
        status_code=status,
        content=_openai_error_body(
            _MESSAGES[code],
            code,
            type_="invalid_request_error" if client_error else "api_error",
            param="body" if client_error else None,
            status=status,
        ),
    )


def _require_admin(request: Request, user: UserContext) -> None:
    """An operator call names its caller: no bearer token is 401 even where the deployment
    runs without JWT enforcement; the handler checks the scope a second time."""
    if not request.headers.get("authorization"):
        raise HTTPException(status_code=401, detail="Authentication required")
    if not (user.is_admin or "audittrace:admin" in user.scopes):
        raise HTTPException(status_code=403, detail="Required scope: audittrace:admin")


def _document_of(catalogue: Catalogue) -> dict[str, Any]:
    models: list[dict[str, Any]] = []
    for entry in catalogue.entries:
        item: dict[str, Any] = {
            "id": entry.id,
            "enabled": entry.enabled,
            "default": entry.default,
        }
        if entry.label is not None:
            item["label"] = entry.label
        if entry.context_length is not None:
            item["context_length"] = entry.context_length
        if entry.tool_call_dialect is not None:
            item["tool_call_dialect"] = entry.tool_call_dialect
        models.append(item)
    return {"version": 1, "models": models}


async def _in_force() -> catalogue_module.CatalogueState:
    """The state in force; switched off, the store is not asked."""
    if not get_settings().model_catalogue_enabled:
        return catalogue_module.CatalogueState(
            catalogue_module.SOURCE_NONE, "off", None
        )
    return await catalogue_module.CATALOGUE.view()


async def _row(
    user: UserContext,
    started: float,
    record: dict[str, Any] | None,
    failure_class: str | None = None,
    error_detail: str | None = None,
) -> int | None:
    return await _persist_interaction(
        _PROJECT,
        _SOURCE,
        _QUESTION if failure_class is None else f"{_QUESTION} refused",
        "" if record is None else _canonical(record),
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
    )


def _requested(sha: str) -> dict[str, Any]:
    return {"version": _RECORD_VERSION, "kind": _KIND, "requested": {"sha256": sha}}


async def _bounded_body(request: Request, max_bytes: int) -> bytes:
    """At most ``max_bytes + 1`` of the request body: enough to tell "too large"."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > max_bytes:
            break
    return bytes(data)


def _candidate(raw: bytes, max_bytes: int) -> tuple[Any, bytes, Catalogue]:
    """``(document, canonical bytes, catalogue)`` of a request body, or ``SchemaError``."""
    if len(raw) > max_bytes:
        raise SchemaError("too large")
    try:
        document: Any = json.loads(raw.decode("utf-8"))
        data = _canonical(document).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise SchemaError("not a JSON document") from exc
    if len(data) > max_bytes:
        raise SchemaError("too large")
    return document, data, SCHEMA.parse(document)


@router.get("/models/catalogue", response_model=None)
async def get_model_catalogue(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """The catalogue in force: 200 ``{document, sha256, outcome, source}``. ``source`` is
    ``object``, ``seed``, ``seed_cold_start`` or ``none`` (with ``document`` null);
    switched off it is ``none`` with outcome ``off``. 401 without a bearer token; 403
    without ``audittrace:admin``."""
    _require_admin(request, user)
    state = await _in_force()
    return JSONResponse(
        {
            "document": (
                None if state.catalogue is None else _document_of(state.catalogue)
            ),
            "sha256": state.sha256,
            "outcome": state.outcome,
            "source": state.source,
        }
    )


@router.put("/models/catalogue", response_model=None)
async def put_model_catalogue(
    request: Request,
    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:admin"]),
    user: UserContext = Depends(require_user),
) -> JSONResponse:
    """Replace the model catalogue. 200 ``{sha256, etag, previous_sha256}``; 400
    ``model_catalogue_invalid`` or ``model_upstream_not_supported`` (a failed row,
    nothing stored); 401 without a bearer token; 403 without ``audittrace:admin``; 503
    ``model_catalogue_not_recorded`` (nothing applied) or
    ``model_catalogue_store_failed``. The ``policy_change`` row is written BEFORE the
    object and records the request. Its ``old`` and ``previous_sha256`` are read from the
    store for this call, switched off too: null when nothing is stored, the stored object
    is too large, or the store does not answer within half the refresh interval."""
    _require_admin(request, user)
    started = time.perf_counter()
    with contextlib.ExitStack() as scope:
        scope.enter_context(bound_message_id(None))
        # the cap of the request-limits policy, read for every write
        max_bytes = (await request_limits.current()).limits.model_catalogue_max_bytes
        raw = await _bounded_body(request, max_bytes)
        try:
            document, data, catalogue = _candidate(raw, max_bytes)
        except UpstreamNotSupportedError:
            sha = hashlib.sha256(raw).hexdigest()
            await _row(
                user,
                started,
                _requested(sha),
                UPSTREAM_NOT_SUPPORTED,
                "the document sets upstream",
            )
            return _refusal(UPSTREAM_NOT_SUPPORTED, 400)
        except SchemaError:
            await _row(
                user,
                started,
                None,
                INVALID,
                "the document failed the model catalogue schema",
            )
            return _refusal(INVALID, 400)
        sha = hashlib.sha256(data).hexdigest()
        old = await catalogue_module.CATALOGUE.stored(
            seeded=get_settings().model_catalogue_enabled
        )
        who = {"user_id": user.user_id, "trace_id": telemetry.current_trace_id_hex()}
        record = _requested(sha) | {
            "old": {
                "outcome": old.outcome,
                "sha256": old.sha256,
                "source": old.source,
            },
            "document": document,
        }
        if await _row(user, started, record) is None:
            logger.error(
                "model catalogue change not recorded; nothing applied", extra=who
            )
            await _row(
                user,
                started,
                _requested(sha),
                NOT_RECORDED,
                "the policy_change row was not stored; nothing was applied",
            )
            return _refusal(NOT_RECORDED, 503)
        try:
            etag = await asyncio.to_thread(
                store.write_object, catalogue_module.BUCKET_KEY, data
            )
        except Exception:  # noqa: BLE001 - any store failure: the stored state is unknown
            catalogue_module.CATALOGUE.reader.reset()
            # message and stack go to the logger, never into the answer or a row
            logger.exception(
                "model catalogue change recorded but not confirmed by the store",
                extra=who,
            )
            await _row(
                user,
                started,
                _requested(sha),
                STORE_FAILED,
                "the object store did not confirm the write",
            )
            return _refusal(STORE_FAILED, 503)
        catalogue_module.CATALOGUE.apply_written(catalogue, sha)
        logger.info("model catalogue changed", extra={**who, "old_source": old.source})
    return JSONResponse({"sha256": sha, "etag": etag, "previous_sha256": old.sha256})
