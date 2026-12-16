"""The wording of the chat catalogue's refusals for the image route (IMAGES-AUDITED).

The codes, statuses, types and challenges of ``bff.chat_refusals`` are unchanged for
``POST /v1/images/generations``; only the sentence names image generation instead of chat
(ADDENDUM-2 section 3), so a user who asked for an image is never told that "chat" is
unavailable. Constants and one function. ``for_route`` fails closed: a refusal added to
``bff.chat_refusals`` without a wording here raises ``KeyError`` at its first use on the
image route (``tests/bff/test_images_route.py`` enumerates the catalogue to catch it
sooner).
"""

from __future__ import annotations

import dataclasses

from bff.chat_refusal import ChatRefusal, RouteName

#: error.code -> the image-route message. The two 401 sentences name neither chat nor
#: images and are the chat ones, byte for byte.
IMAGE_MESSAGES: dict[str, str] = {
    "missing_token": (
        "Sign-in required: this request carries no bearer access token. Sign in and "
        "try again."
    ),
    "invalid_token": (
        "Your sign-in is no longer valid: the access token is invalid or expired. "
        "Sign out and sign in again."
    ),
    "auth_service_unavailable": (
        "Image generation is temporarily unavailable: the sign-in service cannot be "
        "reached or its answer cannot be used. Try again in a moment. If this message "
        "returns, contact an administrator."
    ),
    "token_exchange_refused": (
        "Image generation is unavailable: the sign-in service refused to issue the "
        "access token for this request. Contact an administrator: the cause is the "
        "server configuration, not your prompt."
    ),
    "token_exchange_invalid": (
        "Image generation is unavailable: the sign-in service issued an access token "
        "that the gateway refused. Contact an administrator: the cause is the server "
        "configuration, not your prompt."
    ),
    "upstream_unavailable": (
        "Image generation is temporarily unavailable: the AuditTrace memory server "
        "cannot be reached. Try again in a moment. If this message returns, contact an "
        "administrator."
    ),
    "internal_error": (
        "Image generation is unavailable: the gateway failed unexpectedly. Try again "
        "in a moment. If this message returns, contact an administrator."
    ),
}


def for_route(refusal: ChatRefusal, route: RouteName) -> ChatRefusal:
    """``refusal`` as the answer of ``route``: the chat wording for ``chat`` (the very
    object, untouched), the image wording for ``images``; code, status, type and
    challenge never change."""
    if route == "chat":
        return refusal
    if route == "web_search":
        # Imported here: ``web_search_refusals`` reads ``IMAGE_MESSAGES`` from this module.
        from bff.web_search_refusals import WEB_SEARCH_MESSAGES

        return dataclasses.replace(refusal, message=WEB_SEARCH_MESSAGES[refusal.code])
    return dataclasses.replace(refusal, message=IMAGE_MESSAGES[refusal.code])
