"""Tier decision of ``POST /memory/index`` (WEBUI-CURATOR-TOOL, R2).

A single-file index has two tiers that used to share one local variable:

* the SOURCE tier decides where the object is READ from (the private bucket
  for the caller's own key, the shared bucket otherwise) and which manifest
  row a tombstone check looks at;
* the TARGET tier decides what is WRITTEN: chunk metadata, the pre-write
  authorization, the manifest row, the audit row and the response.

Without ``promote`` they are equal. ``promote=corpus`` is the curator's explicit
publish: the source is the caller's OWN private object (the key starts with the
token's ``sub``) and the target is the shared corpus, which every target
collection must allow through ``memory:corpus:<collection>:write``.

Refusals (400, 403) are not errors: one WARNING without a stack. A 403 on a
publish is also audited (``outcome=failed``) by :func:`refuse_publish`, so the
attempt is on record. An unexpected failure is NOT caught here: it propagates
to the application's handler, the one site that logs it with its stack.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from fastapi import HTTPException

from audittrace.identity import UserContext
from audittrace.routes.memory_write_audit import emit_write_audit

if TYPE_CHECKING:
    from audittrace.routes.memory import MemoryLayer

logger = logging.getLogger(__name__)

PRIVATE: Final = "private"
CORPUS: Final = "corpus"


@dataclass(frozen=True)
class IndexTiers:
    """The resolved tiers of one index request.

    ``layer`` is the layer of the single-file key (``None`` in bulk mode).
    ``publishing`` is true only for ``promote=corpus``.
    """

    source: str
    target: str
    layer: MemoryLayer | None
    publishing: bool = False


def _refuse(detail: str) -> HTTPException:
    logger.warning("index refused: %s", detail)
    return HTTPException(status_code=400, detail=detail)


def resolve_index_tiers(
    file: str | None, user_id: str, promote: str | None
) -> IndexTiers:
    """Resolve source tier, target tier and layer from the TOKEN and the key.

    Tenancy is token-derived (ADR-027 section 1): a key is the caller's own
    private object only when it starts with ``<user_id>/``. Raises 400 for a
    ``promote`` value other than ``corpus``, for ``promote`` without ``file``
    (a bulk rebuild is not a publish), for ``promote`` on a key that is not the
    caller's own, and for a key without a known layer prefix.
    """
    if promote is not None and promote != CORPUS:
        raise _refuse(f"invalid promote {promote!r}; expected 'corpus'")
    if file is None:
        if promote is not None:
            raise _refuse("promote=corpus needs ?file=<your own object key>")
        return IndexTiers(source=CORPUS, target=CORPUS, layer=None)
    # Lazy: ``routes.memory`` imports this module at load time (the precedent
    # in ``memory_manifest.authorize_write``), so the enum cannot be imported
    # at module level without a cycle.
    from audittrace.routes.memory import MemoryLayer  # noqa: PLC0415

    token_prefix = f"{user_id}/"
    own = file.startswith(token_prefix)
    source = PRIVATE if own else CORPUS
    layer_str = (file[len(token_prefix) :] if own else file).split("/", 1)[0]
    try:
        layer = MemoryLayer(layer_str)
    except ValueError:
        # A foreign "<other-sub>/..." key lands here: its first segment is not
        # a layer, so cross-user private reads are impossible by construction.
        raise HTTPException(
            status_code=400,
            detail=(
                "?file= must start with a known layer prefix "
                f"({sorted(known.value for known in MemoryLayer)!r})"
            ),
        ) from None
    if promote is None:
        return IndexTiers(source=source, target=source, layer=layer)
    if not own:
        raise _refuse("promote=corpus publishes your own object: the key must be yours")
    return IndexTiers(source=PRIVATE, target=CORPUS, layer=layer, publishing=True)


async def refuse_publish(
    user: UserContext,
    key: str | None,
    collections: list[str],
    missing: list[str],
    dry_run: bool,
) -> HTTPException:
    """Audit the refused publish (``outcome=failed``) and return its 403.

    The detail names the scope of every collection the caller lacks. The row
    carries the caller's ``sub`` (through *user*), the tier, the key and the
    outcome; it carries no reason, so the owner learns no more than the 403.
    """
    scopes = ", ".join(f"memory:corpus:{c}:write" for c in sorted(missing))
    logger.warning("publish refused: missing %s", scopes)
    await emit_write_audit(
        user=user,
        op="write",
        layer="semantic",
        collection=",".join(collections),
        key=key,
        tier=CORPUS,
        outcome="failed",
        detail_extra={
            "mode": "single_file",
            "dry_run": dry_run,
            "total_chunks": 0,
            "source_key": key,
        },
    )
    return HTTPException(
        status_code=403,
        detail=f"Required scope: {scopes} (or audittrace:admin) to publish to the corpus",
    )
