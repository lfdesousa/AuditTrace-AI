"""How many times a router is mounted on an app, on the fastapi this repo pins (0.162).

Why the earlier check was blind: fastapi 0.162 keeps ``include_router`` results as lazy
``_IncludedRouter`` entries in ``app.routes`` (no ``path``), and ``app.openapi()`` merges
two mounts of one router into ONE path item (it only warns about the duplicate operation
id), so a document comparison reads the same for one mount and for two. The mount itself is
countable: each ``include_router`` call adds one entry whose ``original_router`` is the
router that was included.
"""

from __future__ import annotations

from typing import Any


def mount_count(app: Any, router: Any) -> int:
    return sum(
        1 for entry in app.routes if getattr(entry, "original_router", None) is router
    )
