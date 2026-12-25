"""The web search route's caller-scope pre-check (B6 WEB-SEARCH-AUDITED).

Sibling of ``bff.chat_caller_scope`` (not touched): a caller whose own, verified token
lacks ``audittrace:web_search`` is refused BEFORE any token exchange, with an explicit,
actionable error (RFC 6750 section 3.1 ``insufficient_scope``, HTTP 403) that names web
search, never chat. Scope names and ``sub`` only: no token, no other claim value is logged
or returned.
"""

from __future__ import annotations

import logging

from fastapi.responses import JSONResponse

from bff.web_search_scopes import WEB_SEARCH_SCOPES

logger = logging.getLogger(__name__)

_REQUIRED_SCOPES: tuple[str, ...] = tuple(sorted(WEB_SEARCH_SCOPES))
_CHALLENGE = (
    'Bearer error="insufficient_scope", scope="' + " ".join(_REQUIRED_SCOPES) + '"'
)


def missing_web_search_scopes(inbound_scopes: frozenset[str]) -> list[str]:
    """The required scopes the caller's token does not carry, sorted."""
    return sorted(set(_REQUIRED_SCOPES) - inbound_scopes)


def web_search_insufficient_scope_response(
    inbound_sub: str, missing: list[str]
) -> JSONResponse:
    """Log the refusal as its own event and build the explicit HTTP 403.

    The answer carries ``refusal_code`` so ``refusal_record.attach`` records it under the
    route ``web_search``.
    """
    logger.warning(
        "chat.caller_scope_insufficient sub=%s missing=%s route=web_search",
        inbound_sub,
        ",".join(missing),
    )
    named = ", ".join(f"'{scope}'" for scope in missing)
    response = JSONResponse(
        status_code=403,
        content={
            "error": {
                "message": (
                    "This sign-in cannot search the web: its access token lacks the "
                    f"required scope(s) {named}. Sign out and sign in again. If this "
                    "message returns, ask an administrator to grant the scope(s) to "
                    "this client."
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
