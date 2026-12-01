"""The closed failure set of the image route and the exception that carries it."""

from __future__ import annotations

#: ADDENDUM-2 section 5: the 8 ``failure_class`` values of an image call that did not
#: succeed, and nothing else. The longest is 25 characters; the column is ``String(32)``.
#: The row writer of ``routes/images.py`` refuses a code outside this set.
FAILURE_CLASSES: frozenset[str] = frozenset(
    {
        "images_not_configured",
        "images_bad_request",
        "images_upstream_auth",
        "images_upstream_rejected",
        "images_upstream_error",
        "images_upstream_timeout",
        "images_response_too_large",
        "images_bad_upstream_body",
    }
)


class ImagesError(Exception):
    """A call of the image route that ends in a refusal or an upstream failure.

    ``message`` is shown to the caller (fixed text: it never carries a prompt, a header
    value, a key or upstream text); ``error_detail`` is what the audit row stores (for an
    upstream 4xx, ``status=<n>: <upstream text>``); ``question`` overrides the row's
    ``question`` (an over-long prompt is stored as ``""``, never as text).
    """

    def __init__(
        self,
        failure_class: str,
        status: int,
        message: str,
        *,
        error_detail: str | None = None,
        param: str | None = None,
        question: str | None = None,
    ) -> None:
        super().__init__(failure_class)
        self.failure_class = failure_class
        self.status = status
        self.message = message
        self.error_detail = error_detail if error_detail is not None else message
        self.param = param
        self.question = question
