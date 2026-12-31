"""The intake's side of one staged write of an original to the quarantine.

Every store call runs in a thread and has ended before anything else happens to the
write. A store failure never fails the request: the file is marked lost and the others
go on. Leaving the block of the write without a commit aborts it: no object, no parts.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import TracebackType
from typing import Any, Self

from audittrace.services.image_ingest.in_thread import in_thread
from audittrace.services.image_ingest.intake_items import log_ids

logger = logging.getLogger(__name__)


class StagedFile:
    """``image_id`` is fixed when the write begins: it is part of the object key."""

    def __init__(
        self,
        *,
        user_id: str,
        image_id: str,
        key: str,
        uri: str,
        open_staged: Callable[[], Any],
        remove_object: Callable[[], None],
    ) -> None:
        self.image_id = image_id
        self.uri = uri
        self._user_id = user_id
        self._key = key
        self._open = open_staged
        self._remove_object = remove_object
        self._staged: Any = None
        self._settled = False  # committed or aborted: the store holds no parts
        self.lost = False

    def _extra(self) -> dict[str, str | None]:
        return {**log_ids(self._user_id, self.image_id), "object_key": self._key}

    async def __aenter__(self) -> Self:
        try:
            self._staged = await in_thread(self._open, orphaned=self._drop)
        except Exception:  # noqa: BLE001 - any store failure loses this file only
            self._failed()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.abort()

    def _failed(self) -> None:
        self.lost = True
        logger.exception("image_ingest.quarantine_failed", extra=self._extra())

    async def write(self, piece: bytes) -> None:
        await self._call(lambda: self._staged.write(piece))

    async def end(self) -> None:
        """The last byte is written: send what is left and hold nothing."""
        await self._call(lambda: self._staged.seal())

    async def _call(self, store_call: Callable[[], None]) -> None:
        if self.lost or self._settled:
            return
        try:
            await in_thread(store_call)
        except Exception:  # noqa: BLE001 - any store failure loses this file only
            self._failed()  # the block of the write aborts it

    async def commit(self) -> bool:
        """Make the object; False when the file is lost.

        A failed commit leaves an UNKNOWN state (the store may hold the object), so the
        key is removed; a store that refuses the removal is logged with the key.
        """
        if self.lost or self._settled:
            return False
        return await in_thread(self._commit)

    def _commit(self) -> bool:
        """Commit, and clean up after a failure, in ONE thread call: a cancellation of
        the waiter is raised only after it ended, so it cannot skip the removal."""
        try:
            self._staged.commit()
        except Exception:  # noqa: BLE001 - any store failure loses this file only
            self._failed()
            self._remove_unknown()
            return False
        self._settled = True
        return True

    def _remove_unknown(self) -> None:
        try:
            self._remove_object()
        except Exception:  # noqa: BLE001 - the operator needs the key
            logger.exception(
                "image_ingest.commit_unknown_object_may_exist", extra=self._extra()
            )

    def _drop(self, staged: Any) -> None:
        staged.abort()
        self._settled = True
        logger.info("image_ingest.staged_aborted", extra=self._extra())

    async def abort(self) -> None:
        """Drop the write now; a refused abort is logged and can be tried again."""
        if self._staged is None or self._settled:
            return
        try:
            await in_thread(lambda: self._drop(self._staged))
        except Exception:  # noqa: BLE001 - the answer must not become a 500
            logger.exception("image_ingest.staged_abort_failed", extra=self._extra())
