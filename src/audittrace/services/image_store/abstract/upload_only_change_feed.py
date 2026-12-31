"""The feed of a source that is only written by uploads: it reports no change."""

from __future__ import annotations

from audittrace.services.image_store.abstract.change_batch import ChangeBatch
from audittrace.services.image_store.abstract.change_feed import ChangeFeed


class UploadOnlyChangeFeed(ChangeFeed):
    """No change, and the cursor it was asked with."""

    def changes(self, cursor: str | None) -> ChangeBatch:
        return ChangeBatch((), cursor or "")
