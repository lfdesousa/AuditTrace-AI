"""What the console needs to know before it forwards an image upload (IR-1 ADDENDUM-6 B4).

The console's early size check and its two discard bounds are fields of the request-limits
policy. The console has no path to the memory server, so the BFF answers them from the
limits it has in force: no upstream call, numbers only.
"""

from __future__ import annotations

from typing import Any

from bff import request_limits

#: The policy fields the console enforces. Nothing else is told to it.
FIELDS: tuple[str, ...] = (
    "image_request_max_bytes",
    "console_discard_timeout_seconds",
    "console_discard_max_bytes",
)


def answer() -> dict[str, Any]:
    """``{sha256, limits}`` of what is in force now."""
    limits = request_limits.current()
    return {
        "sha256": request_limits.sha256(),
        "limits": {name: getattr(limits, name) for name in FIELDS},
    }
