"""Which parameter names carry a secret: one closed, tested rule.

``@log_call`` puts a decorated function's arguments into a DEBUG line and into
the span's ``input.value``. A value whose parameter name is secret-shaped is
replaced there by :data:`SECRET_MARKER`: never shown, never shown in part.

The rule reads snake_case words. It is deliberately about NAMES: the value
scrubber (``logging_config.scrub_text``) only knows registered and
token-shaped values, and a password has no shape.

Falsifiability: ``tests/test_log_call_secret_params.py`` runs every word and
pair below positionally and by keyword, and pins names that stay visible.
"""

from __future__ import annotations

SECRET_MARKER = "[REDACTED:secret-param]"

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
        "headers",
        "jwt",
        "passphrase",
        "passwd",
        "password",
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
        ("access", "tokens"),
        ("api", "key"),
        ("api", "keys"),
        ("auth", "header"),
        ("presigned", "url"),
        ("private", "key"),
        ("refresh", "tokens"),
        ("signed", "url"),
    }
)


def is_secret_param(name: str) -> bool:
    """True when a parameter called *name* carries a secret.

    A name ending in ``count`` is a number about secrets, not one of them.
    """
    words = [word for word in name.lower().split("_") if word]
    if not words or words[-1] == "count":
        return False
    return any(word in _SECRET_WORDS for word in words) or any(
        pair in _SECRET_PAIRS for pair in zip(words, words[1:], strict=False)
    )
