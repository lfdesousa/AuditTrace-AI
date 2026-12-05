"""The chat route's caller-scope pre-check (LC10A-CHAT-EXCHANGE-SCOPE).

A caller whose own, verified token lacks a scope the chat turn requires is
refused BEFORE any token exchange, with an explicit, actionable error
(RFC 6750 section 3.1 ``insufficient_scope``, HTTP 403), never a bare 502.
Scope names and ``sub`` only: no token, no other claim value is logged or
returned. Functions only, no I/O beyond the log record.

The 502 of ``bff/app.py`` keeps one meaning: Keycloak answered 200 with a
scope outside the ceiling (``bff.exchange``).
"""

from __future__ import annotations

import logging

from fastapi.responses import JSONResponse

from bff.chat_refusal import RouteName
from bff.chat_scopes import CHAT_SCOPES

logger = logging.getLogger(__name__)

_REQUIRED_SCOPES: tuple[str, ...] = tuple(sorted(CHAT_SCOPES))
_CHALLENGE = (
    'Bearer error="insufficient_scope", scope="' + " ".join(_REQUIRED_SCOPES) + '"'
)


def missing_chat_scopes(inbound_scopes: frozenset[str]) -> list[str]:
    """The required scopes the caller's token does not carry, sorted."""
    return sorted(set(_REQUIRED_SCOPES) - inbound_scopes)


def insufficient_scope_response(
    inbound_sub: str, missing: list[str], *, route: RouteName
) -> JSONResponse:
    """Log the refusal as its own event and build the explicit HTTP 403.

    ``route`` has no default: a route that forgets it fails at its first call instead of
    telling a user who asked for an image that chat is unavailable. Only the opening words
    differ (``cannot use chat`` / ``cannot generate images``); the scope names, code, type,
    status and challenge are the same.
    """
    logger.warning(
        "chat.caller_scope_insufficient sub=%s missing=%s route=%s",
        inbound_sub,
        ",".join(missing),
        route,
    )
    named = ", ".join(f"'{scope}'" for scope in missing)
    what = "use chat" if route == "chat" else "generate images"
    response = JSONResponse(
        status_code=403,
        content={
            "error": {
                "message": (
                    f"This sign-in cannot {what}: its access token lacks the "
                    f"required scope(s) {named}. Sign out and sign in again. If "
                    "this message returns, ask an administrator to grant the "
                    "scope(s) to this client."
                ),
                "type": "invalid_request_error",
                "param": None,
                "code": "insufficient_scope",
                "status": 403,
                "missing_scopes": missing,
            }
        },
        headers={"WWW-Authenticate": _CHALLENGE},
    )
    response.refusal_code = "insufficient_scope"  # type: ignore[attr-defined]
    return response
