"""IR-1 IMAGE-INGEST -- shared rig of the image-ingest tests (not a test module).

* ``LeakRig``: a REAL ``TracerProvider`` with an in-memory exporter behind
  ``telemetry.start_span``, and a log handler that formats every record with the product's
  ``StructuredFormatter``. ``leaks(marker)`` reads what would SHIP: the formatted JSON
  line (so ``extra=`` fields count), every attribute and event of every exported span (so a
  direct ``span.set_attribute`` counts) and therefore the ``input.value`` a ``@log_call``
  capture writes. B6 gate r1, B1 and B2: a no-leak test is only worth its positive control.
* deterministic image bytes built by hand (no decoder is needed to write a PNG).
"""

from __future__ import annotations

import logging
import struct
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from audittrace import telemetry
from audittrace.logging_config import StructuredFormatter

USER = "00000000-0000-4000-8000-0000000000a1"
OTHER = "00000000-0000-4000-8000-0000000000b2"
UPLOAD_SCOPE = "memory:upload:write"
CORPUS_IMAGE_SCOPE = "memory:corpus:images:write"
PATH = "/memory/images"
#: A file name and a pixel payload that must never appear in a log line, a span or a label.
NAME_MARKER = "MARKER-clientname-7f3a-campagne-secrete.png"
BYTES_MARKER = b"MARKER-pixels-91c4"


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def png(width: int = 4, height: int = 4, text: bytes = b"") -> bytes:
    """A valid 8-bit RGB PNG; ``text`` rides in a tEXt chunk (metadata to be stripped)."""
    raw = b"".join(b"\x00" + bytes([40, 80, 120]) * width for _ in range(height))
    body = _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    if text:
        body += _chunk(b"tEXt", b"Comment\x00" + text)
    body += _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>'
PSD = b"8BPS\x00\x01" + b"\x00" * 64
ZIP = b"PK\x03\x04" + b"\x00" * 64
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(StructuredFormatter())
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


class LeakRig:
    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.handler = _Capture()

    def span_text(self) -> list[str]:
        out: list[str] = []
        for span in self.exporter.get_finished_spans():
            out.append(span.name)
            out.extend(f"{k}={v}" for k, v in (span.attributes or {}).items())
            for event in span.events:
                out.extend(f"{k}={v}" for k, v in (event.attributes or {}).items())
        return out

    def leaks(self, marker: str) -> list[str]:
        """Where ``marker`` would ship: ``log:`` lines and ``span:`` attributes."""
        found = [f"log: {line}" for line in self.handler.lines if marker in line]
        found += [f"span: {text}" for text in self.span_text() if marker in text]
        return found

    def span_names(self) -> list[str]:
        return [span.name for span in self.exporter.get_finished_spans()]


@contextmanager
def leak_rig(monkeypatch: Any) -> Iterator[LeakRig]:
    rig = LeakRig()
    monkeypatch.setattr(telemetry, "_tracer", rig.provider.get_tracer("image-ingest-test"))
    root = logging.getLogger()
    saved_level = root.level
    root.addHandler(rig.handler)
    root.setLevel(logging.DEBUG)
    with rig.provider.get_tracer("image-ingest-test").start_as_current_span("test-root"):
        yield rig
    root.removeHandler(rig.handler)
    root.setLevel(saved_level)
    rig.provider.shutdown()
