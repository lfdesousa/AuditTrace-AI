"""One file part while it is read: count, fingerprint, sniff, stage.

Nothing of the file is kept here beyond the first ``SNIFF_BYTES`` needed to name its kind.
A file over the ceiling has its staged write aborted at once (not at the end of the
request); a refused kind is hashed and counted and never staged.
"""

from __future__ import annotations

import contextlib
import hashlib
import time
from collections.abc import Callable
from typing import Any

from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.file_check import SNIFF_BYTES, classify


class FileIntake:
    """Feeds one :class:`CheckedFile` with its bytes."""

    def __init__(
        self,
        checked: CheckedFile,
        *,
        claim: str,
        accepted: tuple[str, ...],
        max_bytes: int,
        stage: Callable[[str], Any],
        staged_files: contextlib.AsyncExitStack,
    ) -> None:
        self.checked = checked
        self._claim = claim
        self._accepted = accepted
        self._max_bytes = max_bytes
        self._stage = stage
        self._staged_files = staged_files
        self._digest = hashlib.sha256()
        self._head = bytearray()
        self._staged: Any = None
        self._started = time.perf_counter()

    async def data(self, piece: bytes) -> None:
        """Take the next bytes of the file."""
        checked = self.checked
        checked.size += len(piece)
        if checked.size > self._max_bytes:
            await self._too_large()
            return
        self._digest.update(piece)
        if checked.kind is None:
            self._head += piece
            if len(self._head) >= SNIFF_BYTES:
                await self._decide()
        elif self._staged is not None:
            await self._staged.write(piece)

    async def end(self) -> None:
        """The last byte was taken."""
        checked = self.checked
        if checked.code != "image_too_large":
            if checked.size == 0:
                checked.code = "image_empty"
            else:
                if checked.kind is None:
                    await self._decide()
                checked.sha256 = self._digest.hexdigest()
                if self._staged is not None:
                    await self._staged.end()
        checked.seconds += time.perf_counter() - self._started

    async def _too_large(self) -> None:
        if self.checked.code == "image_too_large":
            return
        self.checked.code, self.checked.kind = "image_too_large", None
        self._head.clear()
        if self._staged is not None:
            await self._staged.abort()
            self._staged = self.checked.staged = None

    async def _decide(self) -> None:
        """Name the kind from the first bytes; open the staged write of an accepted one."""
        checked = self.checked
        checked.kind, checked.code = classify(
            bytes(self._head[:SNIFF_BYTES]), self._claim, self._accepted
        )
        head, self._head = bytes(self._head), bytearray()
        if checked.code is None:
            self._staged = await self._staged_files.enter_async_context(
                self._stage(str(checked.kind))
            )
            checked.staged = self._staged
            await self._staged.write(head)
