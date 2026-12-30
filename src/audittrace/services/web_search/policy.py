"""The web-search read policy: a FILE in the shared bucket, read at runtime through the
shared ``runtime_config`` reader (operator ruling of 2026-12-15, safeguards (a) to (e)).

Pages are read ONLY under ``all`` and ``listed``. Every other outcome (``none``, ``off`` and
the six non-valid outcomes of the reader) is "snippets only": no page request is made.
Never "all" by default: a missing, unreadable, invalid, oversized or stale file reads nothing.
"""

from __future__ import annotations

import hashlib

from audittrace.services.runtime_config import decode as runtime_decode
from audittrace.services.runtime_config import outcomes as generic
from audittrace.services.runtime_config.reader import RuntimeConfigReader
from audittrace.services.web_search.policy_schema import (
    MAX_HOSTS,
    SCHEMA,
    PolicyValue,
    ReadPolicySchema,
)
from audittrace.services.web_search.read_policy import ReadPolicy

__all__ = [
    "BUCKET_KEY",
    "MAX_BYTES",
    "MAX_HOSTS",
    "MAX_STALE_S",
    "OUTCOMES",
    "READER",
    "REFRESH_S",
    "SCHEMA",
    "current",
    "parse_policy",
]

BUCKET_KEY = "policy/web-search/read-policy.json"
MAX_BYTES = 65536
REFRESH_S = 60
MAX_STALE_S = 300
#: The caller-level values of ``valid`` plus the six non-valid outcomes of the reader.
OUTCOMES: tuple[str, ...] = (
    "all",
    "listed",
    "none",
    "off",
    *(o for o in generic.OUTCOMES if o != generic.VALID),
)

_SCHEMA = ReadPolicySchema()
READER: RuntimeConfigReader[PolicyValue] = RuntimeConfigReader(
    BUCKET_KEY,
    _SCHEMA,
    max_bytes=MAX_BYTES,
    refresh_s=REFRESH_S,
    max_stale_s=MAX_STALE_S,
)


def _of_value(value: PolicyValue, sha256: str | None, etag: str | None) -> ReadPolicy:
    read_pages, hosts, engines = value
    if not read_pages:
        return ReadPolicy("off", (), sha256, etag, engines=engines)
    if hosts == ("*",):
        return ReadPolicy("all", ("*",), sha256, etag, engines=engines)
    return ReadPolicy(
        "listed" if hosts else "none",
        tuple(sorted(hosts)),
        sha256,
        etag,
        engines=engines,
    )


def parse_policy(data: bytes, *, etag: str | None) -> ReadPolicy:
    """The policy of ``data`` as a document in hand (the write path and the tests): ONE
    outcome; ``sha256`` always names ``data``."""
    digest = hashlib.sha256(data).hexdigest()
    if len(data) > MAX_BYTES:
        return ReadPolicy(generic.TOO_LARGE, (), digest, etag)
    outcome, value = runtime_decode.decode(data, _SCHEMA)
    if outcome != generic.VALID:
        return ReadPolicy(outcome, (), digest, etag)
    return _of_value(value, digest, etag)


async def current(*, fresh: bool = False) -> ReadPolicy:
    """The policy in force now (at most ``REFRESH_S`` old; a change needs no restart).
    With ``fresh`` (a policy write, naming what it replaces) what the store holds, never
    a cached copy."""
    snapshot = await (READER.stored() if fresh else READER.current())
    if snapshot.outcome != generic.VALID or snapshot.value is None:
        return ReadPolicy(
            snapshot.outcome,
            (),
            snapshot.sha256,
            snapshot.etag,
            snapshot.served_from_cache,
        )
    policy = _of_value(snapshot.value, snapshot.sha256, snapshot.etag)
    return ReadPolicy(
        policy.outcome,
        policy.hosts,
        policy.sha256,
        policy.etag,
        snapshot.served_from_cache,
        policy.engines,
    )
