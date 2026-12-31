"""The two places the chat router asks the model catalogue (``chat.py`` calls each once).

Switched off (``model_catalogue_enabled`` false, the default) both answer None without
reading anything: the route behaves as it did without the catalogue.
"""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from audittrace.config import get_settings
from audittrace.routes import _upstream_errors as upstream_errors
from audittrace.services.model_catalogue.catalogue import CATALOGUE


async def models_listing() -> JSONResponse | None:
    """``GET /v1/models`` from the catalogue, or None to pass the upstream's list through.
    A listing is not an interaction: no audit row."""
    if not get_settings().model_catalogue_enabled:
        return None
    state = await CATALOGUE.view()
    if state.catalogue is None:
        return upstream_errors.catalogue_unavailable_reply()
    data = []
    for entry in state.catalogue.listed():
        item: dict[str, Any] = {
            "id": entry.id,
            "object": "model",
            "created": 0,
            "owned_by": "audittrace",
            "default": entry.default,
        }
        if entry.label is not None:
            item["label"] = entry.label
        if entry.context_length is not None:
            item["context_length"] = entry.context_length
        data.append(item)
    return JSONResponse({"object": "list", "data": data})


async def check_chat_model(
    payload: dict[str, Any],
    *,
    project: str,
    source: str,
    question: str,
    session_id: str,
    user_id: str,
    input_media: str | None,
) -> JSONResponse | None:
    """The one model decision of a chat request, before any route and any upstream call.

    None means go on; ``payload["model"]`` then holds the id in force (the default when
    the request named none). Otherwise the answer of a refused turn, its ONE row written.
    """
    if not get_settings().model_catalogue_enabled:
        return None
    offer = await CATALOGUE.offer(payload.get("model"))
    if offer.model is not None:
        payload["model"] = offer.model
        return None
    kwargs: dict[str, Any] = {
        "project": project,
        "source": source,
        "question": question,
        "session_id": session_id,
        "user_id": user_id,
        "input_media": input_media,
    }
    if offer.refused is not None:
        return await upstream_errors.model_not_offered_response(offer.refused, **kwargs)
    return await upstream_errors.catalogue_unavailable_response(
        offer.unavailable or "", **kwargs
    )
