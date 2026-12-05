"""Which image upstream a request goes to (IMAGES-AUDITED S5, A4, gate r3 O7)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from audittrace.config import Settings
from audittrace.routes._model_route import resolve_chat_upstream, upstream_host
from audittrace.services.images.errors import ImagesError

DEFAULT_ROUTE_LABEL = "default"


@dataclass(frozen=True, slots=True)
class ResolvedRoute:
    """The upstream of one call. ``label`` is the matched PREFIX or ``default``, never
    the caller's model string (metric label, S6). ``api_key`` is excluded from the repr
    so it cannot reach a log line."""

    label: str
    base_url: str
    host: str
    api_key: str = field(repr=False)


def _not_configured() -> ImagesError:
    return ImagesError(
        "images_not_configured",
        501,
        "Image generation is not supported by this deployment: no image upstream is "
        "configured for this model.",
        param="model",
    )


def route_label(model: str, settings: Settings) -> str:
    """The metric label of ``model``: the matched route PREFIX or ``default``."""
    prefix = resolve_chat_upstream(model, {p: p for p in settings.images_routes}, "")
    return prefix or DEFAULT_ROUTE_LABEL


def resolve_route(model: str, settings: Settings) -> ResolvedRoute:
    """The route for ``model`` or a 501 ``images_not_configured``.

    The PREFIX is resolved by the shared matcher (first match wins, case-insensitive);
    ``""`` selects the default route (``images_url`` / ``images_api_key``). A prefixed
    route whose ``api_key_env`` names a variable that is unset or empty is NOT
    configured: it fails closed (501, nothing sent upstream) rather than call the
    provider without a key. The default route keeps its documented rule: an empty
    ``images_api_key`` sends no ``Authorization`` header.
    """
    prefix = resolve_chat_upstream(model, {p: p for p in settings.images_routes}, "")
    if prefix:
        route = settings.images_routes[prefix]
        key = os.environ.get(route.api_key_env, "") if route.api_key_env else ""
        # No ``api_key_env`` named = a keyless upstream, chosen by the operator; a NAMED
        # variable that is unset or empty is a misconfiguration and fails closed.
        if not route.base_url or (route.api_key_env and not key):
            raise _not_configured()
        return ResolvedRoute(prefix, route.base_url, upstream_host(route.base_url), key)
    if not settings.images_url:
        raise _not_configured()
    return ResolvedRoute(
        DEFAULT_ROUTE_LABEL,
        settings.images_url,
        upstream_host(settings.images_url),
        settings.images_api_key,
    )
