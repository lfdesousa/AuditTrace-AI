"""What applies, given what the reader answered."""

from __future__ import annotations

from dataclasses import dataclass

from audittrace.services.request_limits.value import RequestLimits


@dataclass(frozen=True, slots=True)
class EffectiveLimits:
    """``limits`` is the stored policy only for ``valid``; the defaults otherwise."""

    limits: RequestLimits
    outcome: str
    sha256: str | None
