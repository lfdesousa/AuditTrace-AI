"""What the BFF trusts when it calls upstream: ONE rule for every transport it builds."""

from __future__ import annotations

from bff.config import Settings


def trust(settings: Settings) -> str | bool:
    """``verify`` for httpx: the mounted CA bundle when one is set, else the default trust."""
    return settings.ca_bundle_path or True
