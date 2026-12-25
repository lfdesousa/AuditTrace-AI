"""The wording of the chat catalogue's refusals for the web search route (B6).

Same shape and rule as ``bff.images_refusals``: the codes, statuses, types and challenges
of ``bff.chat_refusals`` are unchanged for ``POST /v1/web/search``; only the sentence names
web search, so a user who asked for a search is never told that "chat" is unavailable. The
two 401 sentences name neither and are the chat ones, byte for byte.
"""

from __future__ import annotations

from bff.images_refusals import IMAGE_MESSAGES

#: error.code -> the web-search-route message.
WEB_SEARCH_MESSAGES: dict[str, str] = {
    "missing_token": IMAGE_MESSAGES["missing_token"],
    "invalid_token": IMAGE_MESSAGES["invalid_token"],
    "auth_service_unavailable": (
        "Web search is temporarily unavailable: the sign-in service cannot be "
        "reached or its answer cannot be used. Try again in a moment. If this message "
        "returns, contact an administrator."
    ),
    "token_exchange_refused": (
        "Web search is unavailable: the sign-in service refused to issue the "
        "access token for this request. Contact an administrator: the cause is the "
        "server configuration, not your query."
    ),
    "token_exchange_invalid": (
        "Web search is unavailable: the sign-in service issued an access token "
        "that the gateway refused. Contact an administrator: the cause is the server "
        "configuration, not your query."
    ),
    "upstream_unavailable": (
        "Web search is temporarily unavailable: the AuditTrace memory server "
        "cannot be reached. Try again in a moment. If this message returns, contact an "
        "administrator."
    ),
    "internal_error": (
        "Web search is unavailable: the gateway failed unexpectedly. Try again "
        "in a moment. If this message returns, contact an administrator."
    ),
}
