"""The scope ``POST /console/images`` exchanges for, and only it (IR-1).

The private upload scope alone: the console can never write the shared corpus, and
the general memory proxy (``bff/memory_scopes.py``) never gains it.
"""

from __future__ import annotations

IMAGE_INGEST_SCOPES: tuple[str, ...] = ("memory:upload:write",)

IMAGE_INGEST_SCOPE_STRING: str = " ".join(IMAGE_INGEST_SCOPES)
