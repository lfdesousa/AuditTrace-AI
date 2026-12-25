"""One interface for reading a page, two implementations (ADDENDUM-1 ruling 1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection

from audittrace.services.web_search.page_record import PageRecord


class PageFetcher(ABC):
    """``LocalPageFetcher`` reads in process (tests, a deployment without a mesh);
    ``RemotePageFetcher`` asks the fetcher workload. Both answer the same record and never
    raise for a page problem."""

    @abstractmethod
    async def fetch(self, url: str, hosts: Collection[str]) -> PageRecord:
        """Read ``url`` under the read policy's ``hosts`` (``["*"]`` or exact names)."""

    async def aclose(self) -> None:
        """Release what the fetcher owns (nothing, by default)."""
