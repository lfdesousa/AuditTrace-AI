"""The in-memory staged write of the fake object stores (the real ``StagedObject``
life cycle; only the three backend steps are in memory)."""

from __future__ import annotations

from collections.abc import Callable

from audittrace_object_storage import StagedObject


class MemoryStagedObject(StagedObject):
    """Parts are held here until ``_complete`` hands the joined bytes to ``store``."""

    def __init__(
        self,
        bucket: str,
        key: str,
        store: Callable[[bytes], None],
        on_abort: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(bucket, key)
        self._store = store
        self._on_abort = on_abort
        self._sent: dict[int, bytes] = {}

    def _send_part(self, number: int, data: bytes) -> str:
        self._sent[number] = data
        return f"etag-{number}"

    def _complete(self, parts: list[tuple[int, str]]) -> None:
        self._store(b"".join(self._sent[number] for number, _ in parts))
        self._sent.clear()

    def _abort(self) -> None:
        self._sent.clear()
        if self._on_abort is not None:
            self._on_abort(self.key)
