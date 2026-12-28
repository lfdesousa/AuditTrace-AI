"""FLEET-ROUTE — model-field routing for the audited chat path.

Resolves which LLM upstream base URL a chat request should be forwarded
to, keyed off the OpenAI-compatible ``model`` field already present on
every ``/v1/chat/completions`` request. This lets fleet agents (builder
on Mistral, reviewer on Qwen — see
``project_local_sovereign_fleet_opencode``) pick their engine by role
while every call still passes through the SAME audited front door
(telemetry-by-AuditTrace, ADR-025/ADR-049).

Generalises the existing ``summarizer_url`` per-role-upstream precedent
(``config.py`` — "falls back to llama_url when the dedicated endpoint is
not running so the feature degrades rather than crashes") to the
interactive chat path, rather than inventing a parallel mechanism.

PER-ROUTE UPSTREAM KEY: :func:`resolve_chat_route` also picks the KEY of the
call. The shared llama key never leaves the default upstream's origin; any other
route sends its own key or none, and a route that is switched off or has no key
is refused. ``resolve_chat_upstream`` (URL only) is what the images route uses.

Kept as a standalone module — synchronous, no I/O beyond reading the named
environment variable —
so it carries its own ≥90% per-file coverage independent of the much
larger ``chat.py``/``_memory_tool_loop.py`` call sites that consume it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import SecretStr

from audittrace.config import ModelRoute
from audittrace.routes._llama_client import is_wellformed_key

#: ``ResolvedChatRoute.label`` when no prefix matched.
DEFAULT_ROUTE_LABEL = "default"
_DEFAULT_PORTS = {"http": 80, "https": 443}
ROUTE_DISABLED = "model_route_disabled"
ROUTE_NOT_CONFIGURED = "model_route_not_configured"
_REFUSAL_MESSAGES = {
    ROUTE_DISABLED: (
        "This model is switched off on this deployment. No request was sent."
    ),
    ROUTE_NOT_CONFIGURED: (
        "This model's upstream key is not configured on this deployment. "
        "No request was sent."
    ),
}


class ModelRouteRefused(Exception):  # noqa: N818 -- the ratified name (A2-R15)
    """A matched route that must not be called. Carries no key and no URL."""

    def __init__(self, code: str, label: str) -> None:
        super().__init__(f"{code}: route {label!r}")
        self.code = code
        self.label = label

    @property
    def message(self) -> str:
        return _REFUSAL_MESSAGES[self.code]


@dataclass(frozen=True, slots=True)
class ResolvedChatRoute:
    """The upstream of one chat call.

    ``api_key`` is a ``SecretStr``: its repr and Langfuse's event serializer both
    mask it. It is unwrapped in one place, the header builder.
    """

    label: str
    base_url: str
    host: str
    api_key: SecretStr


def _origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, lower-cased host and EFFECTIVE port of *url*."""
    parts = urlsplit(url)
    return (
        parts.scheme,
        (parts.hostname or "").lower(),
        parts.port or _DEFAULT_PORTS.get(parts.scheme),
    )


def _checked_shared_key(shared_key: str, label: str) -> str:
    """*shared_key* for a call that sends it: empty or well-formed, else refused."""
    if shared_key and not is_wellformed_key(shared_key):
        raise ModelRouteRefused(ROUTE_NOT_CONFIGURED, label)
    return shared_key


def resolve_chat_route(
    model: str,
    routes: Mapping[str, str | ModelRoute],
    default_url: str,
    shared_key: str,
    environ: Mapping[str, str] | None = None,
) -> ResolvedChatRoute:
    """Resolve the upstream AND the key of one chat call.

    The shared key goes to the default upstream (no prefix matched), and to a
    string-form route only when that route has the default upstream's origin. Every
    other route gets the key its ``api_key_env`` names, or none. Refuses (nothing is
    sent, nothing is called in its place) when the route is switched off, names a
    variable that is unset, empty or not a well-formed key, or would send a
    non-empty shared key that is not well-formed (no key is ever echoed). Keys are
    checked per call; an empty shared key sends no header.
    """
    prefix = resolve_chat_upstream(model, {name: name for name in routes}, "")
    if not prefix:
        return ResolvedChatRoute(
            DEFAULT_ROUTE_LABEL,
            default_url,
            upstream_host(default_url),
            SecretStr(_checked_shared_key(shared_key, DEFAULT_ROUTE_LABEL)),
        )
    route = routes[prefix]
    if isinstance(route, str):
        key = ""
        if _origin(route) == _origin(default_url):
            key = _checked_shared_key(shared_key, prefix)
        return ResolvedChatRoute(prefix, route, upstream_host(route), SecretStr(key))
    if not route.enabled:
        raise ModelRouteRefused(ROUTE_DISABLED, prefix)
    key = ""
    if route.api_key_env:
        env = os.environ if environ is None else environ
        key = env.get(route.api_key_env, "")
        if not is_wellformed_key(key):
            raise ModelRouteRefused(ROUTE_NOT_CONFIGURED, prefix)
    return ResolvedChatRoute(
        prefix, route.base_url, upstream_host(route.base_url), SecretStr(key)
    )


def resolve_chat_upstream(model: str, routes: dict[str, str], default: str) -> str:
    """Resolve the base ``/v1`` upstream URL to use for *model*.

    Iterates *routes* in insertion order and returns the URL for the
    first key whose value is a case-insensitive prefix of *model* — so
    a caller who sets ``{"mistral": "...", "mistral-small": "..."}``
    gets first-match-wins, most-specific-first behaviour by ordering
    the dict accordingly (SPEC invariant 4).

    Falls back to *default* (``settings.llama_url``) when *model* is
    empty/falsy or matches no configured prefix — this is what
    byte-preserves today's single-upstream behaviour when
    ``model_routes`` is the empty dict (SPEC invariant 1:
    default-unchanged; SPEC invariant 3: unknown/empty model never
    crashes, it just falls back).
    """
    if model:
        model_lower = model.lower()
        for prefix, url in routes.items():
            if model_lower.startswith(prefix.lower()):
                return url
    return default


def upstream_host(url: str) -> str:
    """``netloc`` (``host[:port]``) of *url*.

    Used to populate the additive ``audittrace.upstream.host`` trace
    attribute (SPEC invariant 6) so a reviewer can see which engine
    actually served a call without having to reconstruct it from the
    full URL. Falls back to the raw *url* when it has no parseable
    netloc (e.g. a malformed override) so this never raises — trace
    attribution is best-effort, not a correctness gate.
    """
    return urlsplit(url).netloc or url
