"""What the intake applies, given what the reader answered."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class EffectivePolicy:
    """``enabled`` is False for every outcome but ``valid`` with the switch on."""

    enabled: bool
    outcome: str
    sha256: str | None
    accepted_formats: tuple[str, ...] = ()
    keep_original: bool = False
    corpus_max_items: int = 0
    private_max_items_per_owner: int = 0
