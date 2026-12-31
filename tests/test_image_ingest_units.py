"""IR-1 IMAGE-INGEST -- the new server modules (red until they exist).

Closed vocabularies are pinned by EQUALITY and the intake bound structurally (a blocked
holder, never a timer). The storage layer has its own contract suite
(``test_image_store_contract.py``).
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from audittrace.services.image_ingest.formats import ACCEPTED_FORMATS_DEFAULT, KNOWN_KINDS, sniff
from audittrace.services.image_ingest.intake_gate import IntakeGate
from audittrace.services.image_ingest.refusal_codes import ITEM_CODES, REQUEST_CODES
from audittrace.services.image_ingest.refusal_messages import message_for
from audittrace.services.image_ingest.states import IMAGE_INGEST_STATES, PICKUP_STATE
from tests._image_ingest_rig import HEIC, PSD, SVG, ZIP, png


class TestVocabularies:
    def test_the_default_accepted_formats(self) -> None:
        assert ACCEPTED_FORMATS_DEFAULT == ("jpeg", "png", "webp", "gif", "tiff")

    def test_the_known_kinds(self) -> None:
        assert KNOWN_KINDS == frozenset(
            {"jpeg", "png", "webp", "gif", "tiff", "heic", "avif", "bmp", "svg", "pdf", "zip", "psd", "postscript", "unknown"}
        )

    def test_the_states(self) -> None:
        assert IMAGE_INGEST_STATES == frozenset(
            {"pending_scan", "refused", "rejected_malware", "scan_failed", "scan_unrecoverable", "stored", "failed"}
        )
        assert PICKUP_STATE == "stored"

    def test_the_refusal_codes(self) -> None:
        assert ITEM_CODES == frozenset(
            {
                "image_empty", "image_too_large", "image_type_mismatch",
                "image_format_not_supported", "image_svg_not_supported", "image_archive_not_supported",
                "image_pdf_use_documents", "image_heic_not_enabled", "image_format_not_accepted",
                "image_too_many_pixels", "image_decode_failed", "image_decode_timeout",
                "image_pipeline_unavailable", "image_limit_reached",
            }
        )
        assert REQUEST_CODES == frozenset({"image_request_too_large", "image_too_many_files", "image_ingest_disabled", "image_pipeline_unavailable"})

    @pytest.mark.parametrize("code", sorted(["image_svg_not_supported", "image_format_not_supported", "image_heic_not_enabled"]))
    def test_every_refusal_has_a_plain_message(self, code: str) -> None:
        text = message_for(code)
        assert "not supported" in text and len(text) < 200

    def test_an_unknown_code_is_a_programming_error(self) -> None:
        with pytest.raises(ValueError):
            message_for("image_whatever")


class TestSniff:
    @pytest.mark.parametrize(
        ("data", "kind"),
        [(png(), "png"), (SVG, "svg"), (PSD, "psd"), (ZIP, "zip"), (HEIC, "heic"), (b"hello", "unknown"), (b"", "unknown"), (b"%PDF-1.7", "pdf")],
    )
    def test_the_kind_comes_from_the_bytes(self, data: bytes, kind: str) -> None:
        assert sniff(data[:4096]) == kind


class TestIntakeGate:
    async def test_at_most_n_files_are_in_memory_and_the_rest_wait(self) -> None:
        """Structural: two holders block on an Event; a third caller is provably waiting."""
        gate = IntakeGate(limit=2)
        release = threading.Event()
        entered = asyncio.Event()
        inside = 0

        async def hold() -> None:
            nonlocal inside
            async with gate.slot():
                inside += 1
                if inside == 2:
                    entered.set()
                await asyncio.to_thread(release.wait)

        tasks = [asyncio.create_task(hold()) for _ in range(3)]
        await entered.wait()
        await asyncio.sleep(0)
        assert (gate.in_use, gate.waiting) == (2, 1)
        release.set()
        await asyncio.gather(*tasks)
        assert (gate.in_use, gate.waiting, inside) == (0, 0, 3)

    def test_a_limit_below_one_is_refused(self) -> None:
        with pytest.raises(ValueError):
            IntakeGate(limit=0)
