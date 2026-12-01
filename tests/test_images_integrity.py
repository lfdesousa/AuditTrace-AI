"""IMAGES-AUDITED AC4 / AC-C1a -- the image row is inside the tamper-evident content, and
no existing row's hash moves.

* AC4: a row WRITTEN by the route recomputes to ``match``; mutating its ``output_media``
  (a hash, a size, the MIME type, the host) -> ``mismatch``.
* AC-C1a: a chat row written by today's ``_persist_interaction`` (both new arguments at
  their ``None`` default) recomputes to ``match`` and carries ``event_class`` NULL and
  ``output_media`` NULL: ``chat.py``'s call sites are unchanged and hash as before.
* The migration-042 column exists on the model and is nullable (AC-C1a's other half is
  ``tests/test_integrity_evidence.py``: v2 / v3 / v3-image recompute, which a move of
  ``output_media`` into ``_CONTENT_FIELDS`` turns RED -- AC-C1d).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from audittrace.db.models import InteractionRecord
from audittrace.routes.chat import _persist_interaction
from audittrace.services.evidence.integrity_view import integrity_block
from tests._evidence_rig import all_rows
from tests._images_rig import (
    JPEG,
    USER,
    FakeUpstream,
    good_request,
    image_body,
    images_env,
    ok,
    post_images,
)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Any:
    with FakeUpstream() as fake, images_env(monkeypatch, images_url=fake.base_url):
        fake.respond = lambda _i: ok(image_body(JPEG))
        yield fake


class TestAC4TheImageRowIsTamperEvident:
    async def test_a_row_written_by_the_route_is_a_match(
        self, client: Any, served: FakeUpstream
    ) -> None:
        assert post_images(client, good_request()).status_code == 200
        (row,) = await all_rows()
        assert row.output_media is not None
        assert integrity_block(row)["recomputed"] == "match"
        assert "output_media" in integrity_block(row)["hashed_fields"]

    @pytest.mark.parametrize(
        "edit",
        [
            lambda m: m["images"][0].__setitem__("sha256", "0" * 64),
            lambda m: m["images"][0].__setitem__("bytes", 1),
            lambda m: m["images"][0].__setitem__("mime", "image/png"),
            lambda m: m.__setitem__("upstream_host", "elsewhere.example"),
            lambda m: m["images"].append(dict(m["images"][0], index=1)),
        ],
        ids=["sha256", "size", "mime", "host", "extra_image"],
    )
    async def test_mutating_output_media_breaks_the_hash(
        self, client: Any, served: FakeUpstream, edit: Any
    ) -> None:
        post_images(client, good_request())
        (row,) = await all_rows()
        media = json.loads(row.output_media)
        edit(media)
        row.output_media = json.dumps(media, sort_keys=True, separators=(",", ":"))
        assert integrity_block(row)["recomputed"] == "mismatch"

    async def test_a_failed_image_row_is_a_match_too(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request(n=9))
        (row,) = await all_rows()
        assert row.output_media is None
        assert integrity_block(row)["recomputed"] == "match"


class TestACC1aAChatRowHashesAsBefore:
    async def test_a_chat_row_has_no_event_class_no_output_media_and_matches(
        self, client: Any
    ) -> None:
        row_id = await _persist_interaction("p", "s", "q", "a", 1, 2, "sess", "m", USER)
        assert row_id is not None
        (row,) = await all_rows()
        assert row.event_class is None and row.output_media is None
        assert integrity_block(row)["recomputed"] == "match"
        assert "output_media" not in integrity_block(row)["hashed_fields"]

    async def test_the_new_arguments_are_what_sets_the_columns(
        self, client: Any
    ) -> None:
        await _persist_interaction(
            "p",
            "s",
            "q",
            "a",
            0,
            0,
            None,
            "m",
            USER,
            event_class="image_gen",
            output_media='{"images":[],"upstream_host":"h"}',
        )
        (row,) = await all_rows()
        assert (row.event_class, row.output_media) == (
            "image_gen",
            '{"images":[],"upstream_host":"h"}',
        )
        assert integrity_block(row)["recomputed"] == "match"


def test_the_model_column_is_nullable_text() -> None:
    column = InteractionRecord.__table__.columns["output_media"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


class TestTheDocumentedWorkedExample:
    """The public integrity guide's ``output_media`` example is recomputable by a reader:
    stdlib only (a different instrument from ``integrity.content_hash``) AND the repo."""

    GUIDE = (
        __import__("pathlib").Path(__file__).resolve().parent.parent
        / "docs/reference/audittrace/audit-record-integrity.md"
    )

    def _example(self) -> tuple[dict[str, Any], str]:
        import re

        text = self.GUIDE.read_text(encoding="utf-8")
        row = re.search(r"<!-- example-row-output -->\n```json\n(.*?)\n```", text, re.S)
        digest = re.search(r"<!-- example-hash-output -->\n```text\n(\w+)\n```", text)
        assert row is not None and digest is not None
        return json.loads(row.group(1)), digest.group(1)

    def test_the_stdlib_recipe_reproduces_the_documented_hash(self) -> None:
        import hashlib

        row, documented = self._example()
        names = [
            "project",
            "source",
            "question",
            "answer",
            "prompt_tokens",
            "completion_tokens",
            "timestamp",
            "session_id",
            "model",
            "user_id",
            "status",
            "failure_class",
            "error_detail",
            "duration_ms",
            "trace_id",
            "event_class",
            "output_media",
        ]
        payload = {k: row[k] for k in names}
        payload["output_media"] = json.dumps(
            row["output_media"], sort_keys=True, separators=(",", ":")
        )
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        assert hashlib.sha256(canonical.encode()).hexdigest() == documented

    def test_the_repo_agrees(self) -> None:
        from audittrace.integrity import content_hash

        row, documented = self._example()
        fields = dict(row)
        fields["output_media"] = json.dumps(
            row["output_media"], sort_keys=True, separators=(",", ":")
        )
        assert content_hash(fields) == documented
