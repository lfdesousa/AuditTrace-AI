"""The quarantine wrapper passes a staged write through: the guard is for reads."""

from __future__ import annotations

from audittrace.services.quarantine_denying_provider import (
    QuarantineDenyingObjectStorageClient,
)
from tests._image_store_families import DictProvider


def test_a_staged_write_into_quarantine_reaches_the_inner_store() -> None:
    """Breaks if the wrapper drops the write or its content type, or guards it."""
    inner = DictProvider()
    guarded = QuarantineDenyingObjectStorageClient(inner)
    with guarded.staged_put("b", "quarantine/u/s/original", "image/png") as staged:
        staged.write(b"abc")
        staged.commit()
    assert inner.objects[("b", "quarantine/u/s/original")] == (b"abc", "image/png")
