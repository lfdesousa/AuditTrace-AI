"""The fixed answers of a memory route whose backend failed.

A store or database error carries internals (host names, SQL text, bound
values), so none of its text is ever part of an answer: the route answers one
of the constant sentences below and the exception goes to the log, with its
stack; the shared log filter stamps ``user_id`` and ``trace_id`` on it.

Falsifiability: ``tests/test_memory_exception_text.py`` drives every caller with
a real database error and pins the exact status and sentence.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException

logger = logging.getLogger(__name__)

#: 502: the content or vector store refused or failed.
WRITE_FAILED = "Memory-layer write failed"
DELETE_FAILED = "Memory-layer delete failed"

#: 500: the change may have landed but its audit row could not be written.
MUTATION_UNAUDITED = "memory audit-write failed — mutation not confirmed audited"
PROMOTE_UNAUDITED = "memory audit-write failed — promote not confirmed audited"
#: Followed by what the stale-tail removal had done (a constant of the caller).
AUDIT_FAILED_PREFIX = "memory audit-write failed — "


def backend_failure(
    exc: BaseException, detail: str, *, status_code: int = 502
) -> HTTPException:
    """Log *exc* with its stack and return the answer, which is *detail* alone.

    *detail* must be a constant sentence: never anything read from *exc*.
    """
    logger.error("%s", detail, exc_info=exc)
    return HTTPException(status_code=status_code, detail=detail)
