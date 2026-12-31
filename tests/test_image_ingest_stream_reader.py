"""IR-1 ADDENDUM-5 (O3) and ADDENDUM-6 (S1, S3, S4, S7): the streaming reader of
POST /memory/images, and the risks of owning it.

Every test drives ``read_files`` with a scripted body split into pieces, and checks what
reached the staged write byte for byte. No clock, no socket, no temp file.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import tracemalloc
from collections.abc import AsyncIterator
from typing import Any

import pytest

from audittrace.services.image_ingest import file_check, stream_reader
from audittrace.services.image_ingest.body_error import BodyError
from audittrace.services.image_ingest.checked_file import CheckedFile
from audittrace.services.image_ingest.multipart_frames import MultipartFrames

B = b"a5-boundary"
PNG = b"\x89PNG\r\n\x1a\n"
ACCEPTED = ("jpeg", "png")


def part(
    data: bytes,
    *,
    name: str = "files",
    filename: str | None = "x.png",
    extra: bytes = b"",
) -> bytes:
    file_name = f'; filename="{filename}"' if filename is not None else ""
    head = f'--{B.decode()}\r\nContent-Disposition: form-data; name="{name}"{file_name}\r\nContent-Type: image/png\r\n'
    return head.encode() + extra + b"\r\n" + data + b"\r\n"


def body(*parts: bytes) -> bytes:
    return b"".join(parts) + b"--" + B + b"--\r\n"


class Staged:
    def __init__(self, log: list[Staged], index: int) -> None:
        self.index, self.pieces, self.left, self.ended, self.aborted = (
            index, [], False, 0, False)  # fmt: skip
        self.order: list[tuple[str, int]] = log[0].order if log else []
        log.append(self)

    async def write(self, piece: bytes) -> None:
        assert self.ended == 0 and not self.aborted, "a piece after the end"
        self.pieces.append(piece)
        self.order.append(("write", self.index))

    async def end(self) -> None:
        self.ended += 1
        self.order.append(("end", self.index))

    async def abort(self) -> None:
        self.aborted = True
        self.order.append(("abort", self.index))

    @property
    def data(self) -> bytes:
        return b"".join(self.pieces)


class Run:
    """One call of the reader over ``raw`` cut into ``size``-byte pieces."""

    def __init__(
        self,
        raw: bytes,
        size: int = 64,
        *,
        max_files: int = 20,
        max_file_bytes: int = 1 << 20,
        max_parts: int = 10_000,
    ) -> None:
        self.raw, self.size = raw, size
        self.max_files, self.max_file_bytes, self.max_parts = (
            max_files, max_file_bytes, max_parts)  # fmt: skip
        self.staged: list[Staged] = []
        self.read = 0

    async def _stream(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self.raw), self.size):
            self.read += 1
            yield self.raw[start : start + self.size]

    @contextlib.asynccontextmanager
    async def _stage(self, kind: str) -> AsyncIterator[Staged]:
        staged = Staged(self.staged, len(self.staged))
        with contextlib.ExitStack() as leaving:
            leaving.callback(setattr, staged, "left", True)
            yield staged

    async def _go(self) -> list[CheckedFile]:
        async with contextlib.AsyncExitStack() as staged_files:
            return await stream_reader.read_files(
                self._stream(),
                B,
                accepted=ACCEPTED,
                max_files=self.max_files,
                max_file_bytes=self.max_file_bytes,
                max_parts=self.max_parts,
                stage=self._stage,
                staged_files=staged_files,
            )

    def go(self) -> list[CheckedFile]:
        return asyncio.run(self._go())


def refused(run: Run) -> str:
    with pytest.raises(BodyError) as caught:
        run.go()
    return caught.value.reason


ONE, TWO = PNG + b"first" * 900, PNG + bytes(range(256)) * 40


@pytest.mark.parametrize("size", [1, 7, 61, 4096, 1 << 20])
def test_what_is_staged_is_what_was_sent_whatever_the_pieces(size: int) -> None:
    """Breaks if a piece boundary loses, repeats or reorders one byte of a file."""
    run = Run(
        body(part(ONE), part(b"a text", name="note", filename=None), part(TWO)), size
    )
    files = run.go()
    assert [(f.index, f.code, f.kind, f.size) for f in files] == [
        (0, None, "png", len(ONE)),
        (1, None, "png", len(TWO)),
    ]
    assert [s.data for s in run.staged] == [ONE, TWO]
    assert [f.sha256 for f in files] == [
        hashlib.sha256(d).hexdigest() for d in (ONE, TWO)
    ]
    assert all(s.left for s in run.staged)  # every staged write leaves the stack


@pytest.mark.parametrize(
    "inner",
    [B, b"--" + B, b"\r\n--" + B[:-1], b"--" + B + b"--"],
    ids=["boundary", "dashes", "almost_a_line", "closing_text"],
)
@pytest.mark.parametrize("size", [1, 5, 4096])
def test_boundary_text_inside_a_file_is_data(inner: bytes, size: int) -> None:
    """Breaks if text that looks like the boundary, but is not a boundary LINE, cuts a file."""
    data = PNG + b"x" * 50 + inner + b"y" * 50
    run = Run(body(part(data)), size)
    (only,) = run.go()
    assert (only.size, only.sha256, run.staged[0].data) == (
        len(data),
        hashlib.sha256(data).hexdigest(),
        data,
    )


@pytest.mark.parametrize("size", [1, 9, 4096, 1 << 20])
def test_a_boundary_line_inside_a_file_never_stores_bytes_under_the_wrong_hash(
    size: int,
) -> None:
    """A real boundary line inside the data ends the part (RFC 2046): what follows, with valid
    headers, is the NEXT part. Breaks if a file is answered whose staged bytes and sha256
    disagree, or if the bytes after the inner line are joined to the first file."""
    first, second = PNG + b"x" * 50, PNG + b"y" * 50
    inner = (
        b"\r\n--"
        + B
        + b'\r\nContent-Disposition: form-data; name="files"; filename="b.png"\r\nContent-Type: image/png\r\n\r\n'
    )
    run = Run(body(part(first + inner + second)), size)
    files = run.go()
    assert [(f.size, f.sha256, f.code) for f in files] == [
        (len(d), hashlib.sha256(d).hexdigest(), None) for d in (first, second)
    ]
    assert [s.data for s in run.staged] == [first, second]


WHOLE = body(part(ONE), part(TWO))


@pytest.mark.parametrize(
    "cut",
    [len(WHOLE) - 3, len(WHOLE) - 4, len(WHOLE) - len(B) - 6, len(WHOLE) // 2, 40, 0],
    ids=[
        "one_closing_dash",
        "closing_dashes",
        "closing_line",
        "mid_file",
        "mid_headers",
        "empty",
    ],
)
def test_a_body_that_ends_before_its_closing_line_is_malformed(cut: int) -> None:
    """Breaks if a body cut short is taken as complete (a truncated file stored as whole)."""
    assert refused(Run(WHOLE[:cut], 37)) == "malformed"


def test_the_closing_line_needs_no_line_end_after_it() -> None:
    """Control: ``--boundary--`` closes the body; the CRLF after it is optional (RFC 2046)."""
    run = Run(WHOLE[:-2], 37)
    assert [s.data for s in (run.go(), run.staged)[1]] == [ONE, TWO]


CLOSED = WHOLE[:-2]  # ends with the closing line, no CRLF after it
AFTER = {
    "a_second_message": part(ONE) + b"--" + B + b"--\r\n",
    "a_part_and_no_closing": b"\r\n" + part(ONE),
    "one_letter": b"x",
    "a_letter_after_the_line_end": b"\r\nx",
    "two_line_ends": b"\r\n\r\n",
    "a_lone_cr": b"\r",
    "a_lone_lf": b"\n",
    "a_space": b" ",
    "another_closing_line": b"\r\n--" + B + b"--",
}
PIECES = [1, 2, 3, 37, len(CLOSED), len(CLOSED) + 1, len(CLOSED) + 2, 1 << 20]


@pytest.mark.parametrize("size", PIECES)
@pytest.mark.parametrize("extra", sorted(AFTER))
def test_bytes_after_the_closing_line_are_malformed_however_the_body_is_cut(
    extra: str, size: int
) -> None:
    """Breaks if anything but one CRLF after the closing line is accepted in ANY chunking: in
    one piece the parser drops such bytes silently, so the answer depended on the network."""
    assert refused(Run(CLOSED + AFTER[extra], size)) == "malformed"


@pytest.mark.parametrize("size", PIECES)
@pytest.mark.parametrize("end", [b"", b"\r\n"], ids=["nothing", "one_line_end"])
def test_control_the_closing_line_and_at_most_one_line_end_are_accepted_however_cut(
    end: bytes, size: int
) -> None:
    run = Run(CLOSED + end, size)
    assert [f.code for f in run.go()] == [None, None] and [
        s.data for s in run.staged
    ] == [ONE, TWO]


def test_the_closing_text_inside_a_file_without_a_line_start_is_not_the_closing_line() -> (
    None
):
    """Control of the epilogue search: ``x--boundary--`` inside a file is data."""
    data = PNG + b"x--" + B + b"--" + b"tail"
    run = Run(body(part(data)), 1 << 20)
    (only,) = run.go()
    assert only.sha256 == hashlib.sha256(data).hexdigest()


# --- S4: a bound on the number of parts ----------------------------------------------------------


def _field(i: int) -> bytes:
    return part(b"v", name=f"f{i}", filename=None)


@pytest.mark.parametrize("size", [1, 64, 65_536, 1 << 22])
def test_one_part_too_many_is_malformed_at_that_part(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Breaks if the reader has no bound on parts of any kind (the base parser refuses
    the 1,001st field), or if it counts only after a whole piece was parsed."""
    seen: list[int] = []
    original = stream_reader.parse_options_header

    def counted(value: str) -> Any:
        seen.append(1)
        return original(value)

    monkeypatch.setattr(stream_reader, "parse_options_header", counted)
    run = Run(body(*[_field(i) for i in range(200_000)]), size, max_parts=1000)
    assert refused(run) == "malformed"
    assert len(seen) <= 1000, "no part past the bound had its headers handled"
    assert run.read <= len(b"".join(_field(i) for i in range(1001))) // size + 1


def test_the_parser_stops_inside_the_piece_at_the_part_too_many() -> None:
    """Breaks if the count is taken after the parser has walked the whole piece."""
    frames = MultipartFrames(B, 3)
    with pytest.raises(BodyError):
        frames.feed(body(*[_field(i) for i in range(500)]))
    assert frames._parts == 4


def test_control_exactly_the_bound_of_parts_is_read() -> None:
    run = Run(body(*[_field(i) for i in range(999)], part(ONE)), 4096, max_parts=1000)
    (only,) = run.go()
    assert run.staged[0].data == ONE and only.code is None


def test_file_parts_count_as_parts() -> None:
    assert refused(Run(body(*[part(ONE) for _ in range(4)]), 64, max_parts=3)) == (
        "malformed"
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"no boundary at all" * 20,
        b"--" + B + b"\r\nno colon here\r\n\r\ndata\r\n--" + B + b"--\r\n",
    ],
    ids=["garbage", "bad_header"],
)
def test_broken_framing_is_malformed(raw: bytes) -> None:
    assert refused(Run(raw, 16)) == "malformed"


def test_one_file_part_too_many_stops_the_reading_there() -> None:
    """Breaks if the count is taken after the body is read (a part-count bomb is read whole)."""
    parts = [part(PNG + bytes([i]) * 300) for i in range(40)]
    run = Run(body(*parts), 64, max_files=3)
    assert refused(run) == "too_many_files"
    assert len(run.staged) == 3
    assert (
        run.read <= (len(b"".join(parts[:4])) // 64) + 1
    )  # not one piece past the fourth part's headers


def test_fields_that_are_not_files_cost_no_memory_and_no_place() -> None:
    """Breaks if other fields are collected: 5,000 of them are read and dropped."""
    run = Run(
        body(
            *[part(b"v" * 10, name=f"f{i}", filename=None) for i in range(5000)],
            part(ONE),
        ),
        4096,
    )
    (only,) = run.go()
    assert only.index == 0 and run.staged[0].data == ONE


@pytest.mark.parametrize(
    "extra",
    [
        b"".join(b"X-H%d: v\r\n" % i for i in range(9)),
        b"X-Long: " + b"v" * 5000 + b"\r\n",
    ],
    ids=["nine_more_headers", "a_5000_byte_header"],
)
def test_a_header_bomb_is_malformed(extra: bytes) -> None:
    """The bound is the parser's own (8 headers, 4224 bytes): breaks if it is lifted."""
    assert refused(Run(body(part(ONE, extra=extra)), 64)) == "malformed"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (body(part(ONE, filename=None)), "not_a_file"),
        (body(part(ONE, name="other")), "missing"),
        (body(), "missing"),
    ],
    ids=["files_as_text", "no_files_part", "no_part"],
)
def test_a_request_without_a_file_in_files_is_not_a_file(
    raw: bytes, reason: str
) -> None:
    assert refused(Run(raw, 64)) == reason


def test_a_text_part_after_files_is_refused_at_its_position() -> None:
    """Breaks if the answer loses the index of the offending ``files`` entry."""
    with pytest.raises(BodyError) as caught:
        Run(body(part(ONE), part(b"t", filename=None)), 64).go()
    assert (caught.value.reason, caught.value.position) == ("not_a_file", 1)


def test_a_part_without_a_name_is_malformed() -> None:
    raw = body(
        f"--{B.decode()}\r\nContent-Disposition: form-data\r\n\r\nx\r\n".encode()
    )
    assert refused(Run(raw, 64)) == "malformed"


def test_a_boundary_the_parser_refuses_is_malformed() -> None:
    with pytest.raises(BodyError):
        MultipartFrames(b"x" * 100_000, 10)


def test_a_file_over_its_ceiling_is_refused_dropped_and_the_next_one_is_read() -> None:
    """Breaks if the per-file ceiling is checked after the file is in (memory or store)."""
    big = PNG + b"z" * 9000
    run = Run(body(part(big), part(ONE)), 512, max_file_bytes=5000)
    first, second = run.go()
    assert (first.code, first.sha256, first.size > 5000, first.staged, first.kind) == (
        "image_too_large", None, True, None, None)  # fmt: skip
    assert (second.code, run.staged[1].data) == (None, ONE)
    assert len(run.staged[0].data) <= 5000 and run.staged[0].aborted


def test_a_file_of_exactly_the_ceiling_is_accepted() -> None:
    exact = PNG + b"z" * (5000 - len(PNG))
    (only,) = Run(body(part(exact)), 512, max_file_bytes=5000).go()
    assert (only.code, only.size) == (None, 5000)


def test_a_refused_kind_is_hashed_and_counted_and_never_staged() -> None:
    pdf = b"%PDF-1.7 " + b"p" * 6000
    run = Run(body(part(pdf), part(ONE)), 512)
    first, second = run.go()
    assert (first.code, first.kind, first.size, first.sha256) == (
        "image_pdf_use_documents",
        "pdf",
        len(pdf),
        hashlib.sha256(pdf).hexdigest(),
    )
    assert len(run.staged) == 1 and second.code is None


def test_an_empty_file_is_empty() -> None:
    (only,) = Run(body(part(b"")), 64).go()
    assert (only.code, only.size, only.sha256) == ("image_empty", 0, None)


def test_a_short_file_is_classified_at_its_end() -> None:
    (only,) = Run(body(part(PNG + b"s")), 3).go()
    assert (only.code, only.kind, only.size) == (None, "png", len(PNG) + 1)


def test_a_32_mib_file_is_read_without_holding_it() -> None:
    """Breaks if the reader keeps the file (a join, a list of pieces, a buffer that grows).
    The bound is allocation, not time: the traced peak stays under 1 MiB for 32 MiB."""
    piece, total = 65536, 32 * 1024 * 1024
    first = part(PNG + b"\x00" * (piece - len(PNG) - 200))
    block = b"\x01" * piece
    seen = {"bytes": 0, "largest": 0}

    async def stream() -> AsyncIterator[bytes]:
        yield first[:-2]
        for _ in range(total // piece):
            yield block
        yield b"\r\n--" + B + b"--\r\n"

    class Sink:
        async def write(self, data: bytes) -> None:
            seen["bytes"] += len(data)
            seen["largest"] = max(seen["largest"], len(data))

        async def end(self) -> None: ...

        async def abort(self) -> None: ...

    @contextlib.asynccontextmanager
    async def stage(kind: str) -> AsyncIterator[Sink]:
        yield Sink()

    async def go() -> tuple[list[Any], int]:
        async with contextlib.AsyncExitStack() as staged_files:
            tracemalloc.start()
            with contextlib.ExitStack() as tracing:
                tracing.callback(tracemalloc.stop)
                files = await stream_reader.read_files(
                    stream(),
                    B,
                    accepted=ACCEPTED,
                    max_files=1,
                    max_file_bytes=64 * 1024 * 1024,
                    max_parts=10,
                    stage=stage,
                    staged_files=staged_files,
                )
                return files, tracemalloc.get_traced_memory()[1]

    (only,), peak = asyncio.run(go())
    assert only.size == seen["bytes"] > total
    assert seen["largest"] <= piece + file_check.SNIFF_BYTES
    assert peak < 1024 * 1024, peak


# --- S7: each accepted file is ended before the next part is looked at ---------------------------


def test_every_accepted_file_is_ended_once_before_the_next_file_begins() -> None:
    """Breaks if the reader never says a file is complete (its staged write would hold its
    last short part until the request ends: up to 20 such tails per request)."""
    files = [PNG + bytes([i]) * 700 for i in range(5)]
    run = Run(body(*[part(f) for f in files]), 97)
    run.go()
    assert [s.ended for s in run.staged] == [1] * 5
    order = run.staged[0].order
    kinds = [
        (kind, index)
        for position, (kind, index) in enumerate(order)
        if position == 0 or order[position - 1] != (kind, index)
    ]
    assert kinds == [pair for i in range(5) for pair in (("write", i), ("end", i))]


def test_a_file_that_is_refused_or_over_its_ceiling_is_never_ended() -> None:
    run = Run(
        body(part(b"%PDF-1.7 not an image" * 10), part(PNG + b"z" * 5000), part(ONE)),
        64,
        max_file_bytes=1000,
    )
    files = run.go()
    assert [f.code for f in files] == [
        "image_pdf_use_documents",
        "image_too_large",
        "image_too_large",
    ]
    assert [s.ended for s in run.staged] == [0] * len(run.staged)


def test_a_file_over_its_ceiling_is_aborted_at_once_not_at_the_end() -> None:
    """Gate S1: breaks if a refused file keeps its bytes until the request ends."""
    big = PNG + b"z" * 9000
    run = Run(body(part(big), part(ONE)), 512, max_file_bytes=5000)
    run.go()
    order = run.staged[0].order
    assert order.index(("abort", 0)) < order.index(("write", 1)), order


@pytest.mark.parametrize("size", [1, 17])
def test_control_a_file_split_over_pieces_reaches_the_ceiling_once(size: int) -> None:
    """A file that passes the ceiling over many pieces aborts once."""
    run = Run(body(part(PNG + b"z" * 9000)), size, max_file_bytes=5000)
    run.go()
    assert run.staged[0].order.count(("abort", 0)) == 1
