"""Read ``POST /memory/images`` piece by piece: no temp file, no whole file in memory.

A request holds the piece being read plus at most the sniff bytes; what a file holds at
the store is the staged write's business (one part while writing, nothing once ended).
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

from python_multipart.multipart import parse_options_header

from audittrace.services.image_ingest.body_error import BodyError
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.file_check import claimed_type
from audittrace.services.image_ingest.file_intake import FileIntake
from audittrace.services.image_ingest.multipart_frames import MultipartFrames

FILES_FIELD = "files"


def _disposition(headers: dict[str, str]) -> tuple[str, bool]:
    """The field name of a part and whether it is a file part."""
    _, options = parse_options_header(headers.get("content-disposition", ""))
    if b"name" not in options:
        raise BodyError("malformed")
    # presence only: the client's file name is never read
    return options[b"name"].decode("latin-1"), b"filename" in options


async def read_files(
    stream: AsyncIterator[bytes],
    boundary: bytes,
    *,
    accepted: tuple[str, ...],
    max_files: int,
    max_file_bytes: int,
    max_parts: int,
    stage: Callable[[str], Any],
    staged_files: contextlib.AsyncExitStack,
) -> list[CheckedFile]:
    """Every file part of the body, in order.

    ``stage(kind)`` answers the staged write of an accepted file; it is entered on
    ``staged_files``, so every exit of the caller's block aborts what was not committed.
    A part of another field is read and dropped.
    """
    frames = MultipartFrames(boundary, max_parts)
    files: list[CheckedFile] = []
    current: FileIntake | None = None
    async for piece in stream:
        for name, value in frames.feed(piece):
            if name == "part":
                field, is_file = _disposition(value)
                current = None
                if field != FILES_FIELD:
                    continue
                if not is_file:
                    raise BodyError("not_a_file", len(files))
                if len(files) >= max_files:
                    raise BodyError("too_many_files")
                current = FileIntake(
                    CheckedFile(len(files), None),
                    claim=claimed_type(value.get("content-type")),
                    accepted=accepted,
                    max_bytes=max_file_bytes,
                    stage=stage,
                    staged_files=staged_files,
                )
                files.append(current.checked)
            elif current is not None:
                if name == "data":
                    await current.data(value)
                else:
                    await current.end()
                    current = None
    frames.finish()
    if not files:
        raise BodyError("missing")
    return files
