"""Which parameter names carry a secret: one closed, tested rule.

``@log_call`` puts a decorated function's arguments into a DEBUG line and into
the span's ``input.value``. A value whose parameter name is secret-shaped is
replaced there by a marker (:func:`masked_value`): never shown, never shown in
part. The marker is :data:`REDACTED_BEARER` when the value holds a secret
registered for the request (the by-value registry caught it) and
:data:`REDACTED_PARAM` when only the name says so.

The rule reads the words of a name (snake_case and camelCase, any letter case,
trailing digits ignored). It is deliberately about NAMES: the value
scrubber (``logging_config.scrub_text``) only knows registered and
token-shaped values, and a password has no shape.

Falsifiability: ``tests/test_log_call_secret_params.py`` runs every word and
pair below positionally and by keyword, and pins names that stay visible.
"""

from __future__ import annotations

import re

from audittrace.identity import request_secrets

REDACTED_PARAM = "[REDACTED:secret-param]"
REDACTED_BEARER = "[REDACTED:bearer]"

#: Where a camelCase name starts a new word (``accessToken``, ``APIKey``).
_CAMEL_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_DIGITS = "0123456789"

#: Any one of these words makes the name secret.
_SECRET_WORDS = frozenset(
    {
        "apikey",
        "authorization",
        "bearer",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "creds",
        "dsn",
        "headers",
        "jwt",
        "passphrase",
        "passwd",
        "password",
        "passwords",
        "pwd",
        "secret",
        "secrets",
        "token",
    }
)

#: Two adjacent words that make the name secret. ``tokens`` alone is a count or
#: a list of search words here (``max_tokens``), so it needs its qualifier.
_SECRET_PAIRS = frozenset(
    {
        ("access", "key"),
        ("access", "keys"),
        ("access", "tokens"),
        ("api", "key"),
        ("api", "keys"),
        ("auth", "header"),
        ("auth", "tokens"),
        ("client", "assertion"),
        ("code", "verifier"),
        ("connection", "string"),
        ("encryption", "key"),
        ("encryption", "keys"),
        ("hmac", "key"),
        ("id", "tokens"),
        ("kms", "key"),
        ("presigned", "url"),
        ("private", "key"),
        ("private", "keys"),
        ("refresh", "tokens"),
        ("signed", "url"),
        ("signing", "key"),
        ("signing", "keys"),
    }
)


def is_secret_param(name: str) -> bool:
    """True when a parameter called *name* carries a secret.

    A name ending in ``count`` is a number about secrets, not one of them.
    """
    parts = _CAMEL_BREAK.sub("_", name).lower().split("_")
    words = [word for part in parts if (word := part.rstrip(_DIGITS))]
    if not words or words[-1] == "count":
        return False
    return any(word in _SECRET_WORDS for word in words) or any(
        pair in _SECRET_PAIRS for pair in zip(words, words[1:], strict=False)
    )


def masked_value(value: object) -> str:
    """The marker that replaces *value* under a secret-shaped name.

    :data:`REDACTED_BEARER` says which mechanism saw the value: it is shown only
    when the value holds a secret registered for this request, so a broken
    registration is visible in the trace. Nothing of *value* is returned.
    """
    if isinstance(value, str) and any(known in value for known in request_secrets()):
        return REDACTED_BEARER
    return REDACTED_PARAM
