"""The request-limits policy: a file in the shared bucket, read through the shared reader.

Only a ``valid`` policy can raise a number. Under every other outcome each field is the
LOWER of the last valid policy this process read and the built-in default, so a missing,
broken or unreachable policy never lifts a limit and never stops the service (ADDENDUM-6 S2).
A process that never read a valid policy has the defaults.

The built-in defaults of the five image-intake fields are the five settings that held these
numbers before the policy existed (ADDENDUM-6 B3): a stored policy overrides each of them.
"""

from __future__ import annotations

import dataclasses

from audittrace.config import get_settings
from audittrace.services.request_limits.effective import EffectiveLimits
from audittrace.services.request_limits.schema import RequestLimitsSchema
from audittrace.services.request_limits.value import DEFAULTS, RequestLimits, strictest
from audittrace.services.runtime_config import outcomes
from audittrace.services.runtime_config.reader import RuntimeConfigReader
from audittrace.services.runtime_config.snapshot import ConfigSnapshot

POLICY_KEY = "policy/request-limits/policy.json"
POLICY_MAX_BYTES = 65536

READER: RuntimeConfigReader[RequestLimits] = RuntimeConfigReader(
    POLICY_KEY,
    RequestLimitsSchema(),
    max_bytes=POLICY_MAX_BYTES,
    refresh_s=60,
    max_stale_s=300,
)


def defaults() -> RequestLimits:
    """The built-in defaults. The image-intake numbers come from their settings."""
    settings = get_settings()
    return dataclasses.replace(
        DEFAULTS,
        image_request_max_bytes=settings.image_ingest_max_request_bytes,
        image_file_max_bytes=settings.image_ingest_max_bytes,
        image_max_files=settings.image_ingest_max_files,
        image_request_places=settings.image_ingest_request_concurrency,
        image_body_timeout_seconds=settings.image_ingest_body_timeout_seconds,
    )


def effective(snapshot: ConfigSnapshot[RequestLimits]) -> EffectiveLimits:
    """What ONE read says: the stored policy when valid, the defaults otherwise."""
    value = snapshot.value
    if snapshot.outcome != outcomes.VALID or value is None:
        return EffectiveLimits(defaults(), snapshot.outcome, None)
    return EffectiveLimits(value, snapshot.outcome, snapshot.sha256)


class LastGood:
    """The last valid policy this process read, and what is in force now."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.valid: RequestLimits | None = None
        self.valid_now = False

    def apply(self, read: EffectiveLimits) -> EffectiveLimits:
        self.valid_now = read.outcome == outcomes.VALID
        if self.valid_now:
            self.valid = read.limits
        elif self.valid is not None:
            read = EffectiveLimits(
                strictest(self.valid, read.limits), read.outcome, None
            )
        return read

    def limits(self) -> RequestLimits:
        if self.valid is None:
            return defaults()
        return self.valid if self.valid_now else strictest(self.valid, defaults())


HELD = LastGood()


async def current(*, fresh: bool = False) -> EffectiveLimits:
    """The limits in force now.

    With ``fresh`` (a policy write, naming what it replaces) the store is asked now.
    When it cannot answer, what is stored is unknown: ``unreadable`` with no hash,
    and the limits in force do not move."""
    snapshot = await READER.current(fresh=fresh)
    if fresh and snapshot.served_from_cache:
        return EffectiveLimits(HELD.limits(), outcomes.UNREADABLE, None)
    return HELD.apply(effective(snapshot))


def in_force() -> RequestLimits:
    """What the last ``current()`` put in force (for the places that cannot wait)."""
    return HELD.limits()
