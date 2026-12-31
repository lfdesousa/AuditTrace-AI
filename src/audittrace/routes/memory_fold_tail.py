"""The chunks an earlier, longer fold of a file left past the end of a new one.

A fold writes chunks ``0..n-1``. If an earlier fold of the same file wrote more,
its chunks at index ``n`` and above stay in ChromaDB and in the manifest: the
old text stays readable and recallable. The fold finds that tail and authorizes
its removal BEFORE it writes anything, and removes it after its own chunks land.
The removal is audited twice: an intent record before anything is deleted
(write-ahead, #508 r8; without it nothing is removed and the fold fails), with
audit status ``pending`` (#508 r10), and an outcome record after, ``removed``
(``success``) or ``failed`` (``failed``) (#508 r9).

A fold that yields NO chunk (a blank document) has ``n = 0``: the "tail" is every
chunk of the file, and it is removed the same way (gate r3 S14). Without that,
the previous fold would stay readable, ``verified``, while the stored object is
blank.

A PDF's chunk ids are per page, so its tail is not one contiguous run:
:func:`find_document_rows` lists what the document already has, and the PDF
writer drops the rows its new run did not write (#508 r7), except those of a
page it skipped for a cause that does not remove, from the same file bytes
(#508 r8, r9).
"""

from __future__ import annotations

import dataclasses
import functools
import logging
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException

from audittrace.identity import UserContext
from audittrace.routes.memory_backend_errors import (
    AUDIT_FAILED_PREFIX,
    backend_failure,
)
from audittrace.routes.memory_write_support import semantic_key
from audittrace.services.memory_audit import (
    MEMORY_AUDIT_STATUS_PENDING,
    emit_memory_audit_event,
)
from audittrace.services.memory_chunk_ids import (
    CHUNK_READ_WINDOW,
    chunk_id,
    document_chunk_ids,
)
from audittrace.services.memory_keys import private_physical_id
from audittrace.services.memory_manifest import authorize_write

logger = logging.getLogger(__name__)

#: Audit status of each removal state; any other state is a ``success``.
_STATE_STATUS = {"removing": MEMORY_AUDIT_STATUS_PENDING, "failed": "failed"}

#: Rows per ``get`` of one document's chunks (#508 r11). One ChromaDB ``get``
#: cannot return more than 32766 rows ("too many SQL variables") and costs the
#: server memory for every row it does return.
DOCUMENT_PAGE_SIZE = 1000


@dataclasses.dataclass(frozen=True, slots=True)
class StaleTail:
    """The rows an earlier fold of *filename* left at index >= the new chunk
    count: ``(logical id, ChromaDB id)`` each, and the work to remove them."""

    col_name: str
    filename: str
    rows: tuple[tuple[str, str], ...]
    #: ChromaDB id -> page, filled for a PDF's rows only.
    pages: dict[str, int] = dataclasses.field(default_factory=dict)
    #: ChromaDB id -> the stored ``document_hash`` (``None`` if it has none).
    hashes: dict[str, str | None] = dataclasses.field(default_factory=dict)

    @property
    def keys(self) -> list[str]:
        """The manifest keys of the tail, one per logical chunk."""
        return sorted({semantic_key(self.col_name, lid) for lid, _ in self.rows})

    def without(
        self, written: set[str], *, keeps_page: Callable[[int, str | None], bool]
    ) -> StaleTail:
        """The rows whose LOGICAL id the new run did not write and which
        *keeps_page* (page, stored hash) does not keep."""
        rows = tuple(
            (lid, pid)
            for lid, pid in self.rows
            if lid not in written and not keeps_page(self.pages[pid], self.hashes[pid])
        )
        return dataclasses.replace(self, rows=rows)

    async def authorize(
        self, manifest_service: Any | None, user: UserContext, tier: str
    ) -> None:
        """The pre-write choke for the tail, exactly as for the chunks the fold
        writes. Raises ``ManifestAuthorizationError`` before anything is
        written."""
        if manifest_service is None:
            return
        for key in self.keys:
            await authorize_write(
                manifest_service, user, "semantic", key, requested_tier=tier
            )

    async def _record(
        self,
        user: UserContext,
        tier: str,
        ids: list[str],
        state: str,
        *,
        failure: str,
        **extra: Any,
    ) -> None:
        """Write one removal record; raise a 500 saying *failure* if it cannot
        be written. ``state=removing`` carries the audit status ``pending``,
        ``state=failed`` the status ``failed``."""
        try:
            await emit_memory_audit_event(
                user=user,
                op="delete",
                layer="semantic",
                collection=self.col_name,
                key=self.filename,
                tier=tier,
                outcome=_STATE_STATUS.get(state, "success"),
                detail_extra={
                    "reason": "refold_stale_tail",
                    "state": state,
                    "chunk_ids": ids,
                    **extra,
                },
            )
        except Exception as exc:
            raise backend_failure(
                exc, AUDIT_FAILED_PREFIX + failure, status_code=500
            ) from exc

    async def drop(
        self,
        collection: Any,
        manifest_service: Any | None,
        user: UserContext,
        tier: str,
        *,
        caller_can_write_shared: bool,
    ) -> int:
        """Record the intent to remove the tail, tombstone its manifest rows,
        delete the rows, then record the outcome. Each record names the chunk
        ids and the *tier* the fold ran under (the same one its own write audit
        records). Returns how many chunks were removed.

        Write-ahead: if the intent record (``state=removing``, status
        ``pending``) cannot be written nothing is removed and this raises. A failed tombstone or delete is
        recorded as ``state=failed`` (audit status ``failed``) and re-raised; a
        retry records and deletes again. An outcome record that cannot be
        written after the delete raises too: the intent record stays alone,
        ``pending``, saying only that a removal was started."""
        if not self.rows:
            return 0
        ids = sorted({lid for lid, _ in self.rows})

        record = functools.partial(self._record, user, tier, ids)
        await record("removing", failure="nothing was removed")
        try:
            if manifest_service is not None:
                # One transaction; a key with no manifest row (a PDF chunk) is
                # skipped, not raised.
                await manifest_service.record_delete_many(
                    "semantic",
                    self.keys,
                    user.user_id,
                    caller_can_write_shared=caller_can_write_shared,
                )
            await collection.delete(ids=[pid for _, pid in self.rows])
        except Exception:
            try:
                await record("failed", failure="the failure was not recorded")
            except HTTPException:
                # The removal error below is the one the caller needs.
                logger.exception("stale tail failure of %s unrecorded", self.filename)
            raise
        await record(
            "removed",
            failure="the removal happened but its outcome was not recorded",
            removed=len(ids),
        )
        logger.info("fold removed %d stale tail chunks of %s", len(ids), self.filename)
        return len(ids)


async def find_stale_tail(
    collection: Any,
    user: UserContext,
    tier: str,
    col_name: str,
    filename: str,
    *,
    kept: int,
) -> StaleTail:
    """The :class:`StaleTail` of *filename*: every chunk at index >= *kept* that
    this caller's fold may remove: its own new-form rows, and (private tier) its
    own rows still stored at the bare pre-LC-9 id. The tail is contiguous from
    *kept*, so the walk ends at the first empty window."""
    stale: list[tuple[str, str]] = []
    start = kept
    while True:
        logical = document_chunk_ids(
            col_name, filename, start, start + CHUNK_READ_WINDOW
        )
        found: list[tuple[str, str]] = []
        if tier == "corpus":
            present = set((await collection.get(ids=logical, include=[]))["ids"])
            found = [(lid, lid) for lid in logical if lid in present]
        else:
            owned = [private_physical_id(user, lid) for lid in logical]
            present = set((await collection.get(ids=owned, include=[]))["ids"])
            found = [
                (lid, pid)
                for lid, pid in zip(logical, owned, strict=True)
                if pid in present
            ]
            legacy = await collection.get(ids=logical, include=["metadatas"])
            for lid, meta in zip(legacy["ids"], legacy["metadatas"], strict=True):
                if (meta or {}).get("user_id") == user.user_id and (meta or {}).get(
                    "tier"
                ) == "private":
                    found.append((lid, lid))
        if not found:
            return StaleTail(col_name, filename, tuple(stale))
        stale.extend(found)
        start += CHUNK_READ_WINDOW


async def _metadata_by_id(
    collection: Any, where: dict[str, Any]
) -> dict[str, dict[str, Any] | None]:
    """``{id: metadata}`` of every row *where* matches, in pages of
    :data:`DOCUMENT_PAGE_SIZE`. A failed page raises.

    Offset pages are no snapshot: a row deleted between two of them moves the
    later rows down, past the next offset (measured on 1.5.7). So a result of
    more than one page is read a second time from the last page down, where a
    moved row lands in a page still to be read.
    """
    found: dict[str, dict[str, Any] | None] = {}

    async def page(offset: int) -> int:
        got = await collection.get(
            where=where,
            include=["metadatas"],
            limit=DOCUMENT_PAGE_SIZE,
            offset=offset,
        )
        found.update(zip(got["ids"], got["metadatas"], strict=True))
        return len(got["ids"])

    last = 0
    while await page(last) == DOCUMENT_PAGE_SIZE:
        last += DOCUMENT_PAGE_SIZE
    if last:
        for offset in range(last, -1, -DOCUMENT_PAGE_SIZE):
            await page(offset)
    return found


async def find_document_rows(
    collection: Any,
    user: UserContext,
    tier: str,
    col_name: str,
    filename: str,
    *,
    source_key: str,
    category: str,
) -> StaleTail:
    """Every chunk of one PDF that a write at *tier* by this caller may remove.

    A row counts only when its id is the one the PDF writer derives for
    ``(source_key, page, chunk)``, so a row that merely claims the
    ``source_key`` is never touched, and *category* separates the same file
    name under ``episodic/`` and ``procedural/``. Ownership is as in
    :func:`find_stale_tail`: corpus takes bare ids not stamped private; private
    takes the caller's own prefixed ids and their own bare pre-LC-9 rows.
    """
    stored = await _metadata_by_id(collection, {"source_key": source_key})
    rows: list[tuple[str, str]] = []
    pages: dict[str, int] = {}
    hashes: dict[str, str | None] = {}
    for pid, raw_meta in stored.items():
        meta = raw_meta or {}
        lid = chunk_id(
            col_name, f"{source_key}:p{meta.get('page')}", meta.get("chunk", -1)
        )
        own_bare = pid == lid and meta.get("user_id") == user.user_id
        if tier == "corpus":
            mine = pid == lid and meta.get("tier") != "private"
        else:
            mine = pid == private_physical_id(user, lid) or (
                own_bare and meta.get("tier") == "private"
            )
        if mine and meta.get("category") == category:
            rows.append((lid, pid))
            pages[pid] = meta["page"]
            hashes[pid] = meta.get("document_hash")
    return StaleTail(col_name, filename, tuple(rows), pages, hashes)
