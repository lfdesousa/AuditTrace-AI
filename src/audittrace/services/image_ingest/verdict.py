"""What a verdict means for one image row."""

from __future__ import annotations

from dataclasses import dataclass

from audittrace.services.image_ingest.states import state_for_code


@dataclass(frozen=True, slots=True)
class ImageVerdict:
    """The terminal values written onto the row."""

    scan_id: str
    state: str
    refusal_code: str | None = None
    detected_format: str | None = None
    clean_format: str | None = None
    width: int | None = None
    height: int | None = None
    sha256_clean: str | None = None
    sha256_thumbnail: str | None = None
    phash: str | None = None
    bytes_clean: int | None = None
    source_uri: str | None = None
    warnings: tuple[str, ...] = ()

    @classmethod
    def refused(cls, scan_id: str, code: str) -> ImageVerdict:
        """A refusal or a failure named by an item code."""
        return cls(scan_id=scan_id, state=state_for_code(code), refusal_code=code)
