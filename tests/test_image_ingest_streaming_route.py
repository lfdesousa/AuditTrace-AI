"""IR-1 step 4 -- ``POST /memory/images`` reads its body piece by piece into staged writes.

Every request goes through the whole application at the ASGI boundary
(``tests/_image_ingest_rig_a3.py``); rows are read from the store. No wall-clock assert.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from typing import Any

import pytest
import starlette.formparsers
from sqlalchemy import select

from audittrace import config, dependencies
from audittrace.db.models import ImageItem
from audittrace.services.image_ingest import intake_rows
from tests import _image_ingest_rig_a3 as rig_a3
from tests._image_ingest_rig import PATH, png
from tests._image_ingest_rig_a3 import BOUNDARY, Shape, drive, identity, rows
from tests._image_stream_rig import (
    CLOSING,
    GoneBody,
    HangingBody,
    file_part,
    install,
    policy_of,
    shape,
)

PNG = png()
TWO = file_part(PNG) + file_part(PNG) + CLOSING


@pytest.fixture(autouse=True)
def _settings_reread() -> Iterator[None]:
    yield
    config.get_settings.cache_clear()


def send(
    client: Any,
    monkeypatch: Any,
    what: Shape,
    events: list[str] | None = None,
    **more: Any,
) -> Any:
    with identity([] if events is None else events):
        return drive(client, monkeypatch, what, events, **more)


def classes(client: Any) -> list[str | None]:
    return [row.failure_class for row in rows(client)]


def codes(answer: Any) -> list[str | None]:
    return [item["code"] for item in answer.json()["items"]]


class TestStored:
    def test_each_file_is_one_object_with_its_bytes_and_rows_come_first(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if a commit precedes the rows (an object without a row) or loses bytes."""
        provider = install(monkeypatch)
        original = intake_rows.reserve

        async def reserve(*args: Any, **kwargs: Any) -> None:
            await original(*args, **kwargs)
            provider.events.append("reserved")

        monkeypatch.setattr(intake_rows, "reserve", reserve)
        big = PNG + b"\x00" * (11 * 1024 * 1024)
        body = file_part(big) + file_part(PNG) + CLOSING
        answer = send(client, monkeypatch, shape(body, piece=65536))
        assert answer.status == 202, answer.body
        items = answer.json()["items"]
        stored = {
            key.split("/")[2]: data for (_, key), (data, _) in provider.objects.items()
        }
        assert stored == {items[0]["image_id"]: big, items[1]["image_id"]: PNG}
        assert provider.events.count("commit") == 2 and "abort" not in provider.events
        assert provider.events.index("reserved") < provider.events.index("commit")

    def test_a_refused_kind_is_never_staged(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        body = file_part(b"%PDF-1.7 x", claim="application/pdf") + CLOSING
        answer = send(client, monkeypatch, shape(body))
        assert codes(answer) == ["image_pdf_use_documents"]
        assert provider.staged == [] and provider.objects == {}


def item_states(client: Any) -> dict[str, str]:
    """``image id -> state`` of every stored image row."""

    async def read() -> dict[str, str]:
        sessions = dependencies.get_postgres_factory().get_session_factory()
        async with sessions() as session:
            found = (await session.execute(select(ImageItem))).scalars()
            return {str(row.id): str(row.state) for row in found}

    assert client.portal is not None
    return dict(client.portal.call(read))


JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 64


class TestWhereTheOriginalGoes:
    @pytest.mark.parametrize(
        ("env", "bucket"),
        [
            ({}, "memory-shared"),
            (
                {
                    "AUDITTRACE_OBJECT_STORAGE_BACKEND": "aws",
                    "AUDITTRACE_AWS_BUCKET": "rig-bucket",
                },
                "rig-bucket",
            ),
        ],
        ids=["minio", "aws"],
    )
    def test_the_backend_chooses_the_bucket(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        bucket: str,
    ) -> None:
        """Breaks if the rig and pilot backend writes to the laptop's bucket."""
        provider = install(monkeypatch)
        what = shape(file_part(PNG) + CLOSING, env=env)
        answer = send(client, monkeypatch, what)
        assert answer.status == 202, answer.body
        assert [found for found, _ in provider.objects] == [bucket]

    def test_each_original_is_stored_with_the_type_of_its_bytes(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        body = file_part(PNG) + file_part(JPEG, claim="image/jpeg") + CLOSING
        answer = send(client, monkeypatch, shape(body))
        assert codes(answer) == [None, None], answer.body
        stored = {data: kind for data, kind in provider.objects.values()}
        assert stored == {PNG: "image/png", JPEG: "image/jpeg"}

    def test_a_failed_commit_removes_the_key_it_was_writing(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if the removal names another key: the unknown object would stay."""
        provider = install(monkeypatch)
        provider.failures["commit"] = 1
        answer = send(client, monkeypatch, shape(TWO))
        assert answer.status == 202, answer.body
        lost = provider.staged[0]
        assert provider.removed == [(lost.bucket, lost.key)]


class TestFreedAtOnce:
    def test_a_file_over_the_ceiling_is_aborted_before_the_rest_is_read(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Gate S1: breaks if a refused file's part is held until the request ends."""
        events: list[str] = []
        provider = install(monkeypatch, events)
        policy_of(monkeypatch, image_file_max_bytes=5000)
        body = file_part(PNG + b"z" * 9000) + file_part(PNG + b"a" * 4000) + CLOSING
        answer = send(client, monkeypatch, shape(body, piece=512), events)
        assert answer.status == 202, answer.body
        assert codes(answer) == ["image_too_large", None]
        assert provider.states == ["aborted", "committed"]
        assert len(provider.objects) == 1
        last_read = max(i for i, event in enumerate(events) if event == "read")
        assert events.index("abort") < last_read - 8, events

    def test_a_file_over_the_cap_is_aborted(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        monkeypatch.setattr(intake_rows, "cap_of", lambda policy, tier: 1)
        answer = send(client, monkeypatch, shape(TWO))
        assert codes(answer) == [None, "image_limit_reached"]
        assert provider.states == ["committed", "aborted"]


class TestPolicyFieldsAreRead:
    """ADDENDUM-6 P5: one probe per field, each changed by the policy in force."""

    def test_the_file_count(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        events: list[str] = []
        provider = install(monkeypatch, events)
        policy_of(monkeypatch, image_max_files=2)
        body = file_part(PNG) * 2 + file_part(PNG + b"z" * 100_000) + CLOSING
        what = shape(body, piece=512)
        answer = send(client, monkeypatch, what, events)
        assert answer.status == 413, answer.body
        assert answer.json()["code"] == "image_too_many_files"
        assert classes(client) == ["image_too_many_files"], "one row, the handler's"
        assert provider.states == ["aborted", "aborted"] and provider.objects == {}
        assert answer.reads < len(what.chunks) // 2, "not read past the extra part"

    def test_the_part_count(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        provider = install(monkeypatch)
        policy_of(monkeypatch, image_max_parts=2)
        answer = send(client, monkeypatch, shape(file_part(PNG) * 3 + CLOSING))
        assert (answer.status, answer.json()) == (
            400,
            {"detail": "Invalid multipart data."},
        )
        assert classes(client) == ["image_request_malformed"]
        assert set(provider.states) <= {"aborted"} and provider.objects == {}

    def test_the_file_ceiling(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(monkeypatch)
        policy_of(monkeypatch, image_file_max_bytes=len(PNG) - 1)
        answer = send(client, monkeypatch, shape(file_part(PNG) + CLOSING))
        assert codes(answer) == ["image_too_large"]

    def test_the_body_deadline(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The deadline of the policy ends a body that stalls mid-file; nothing stays."""
        provider = install(monkeypatch)
        policy_of(monkeypatch, image_body_timeout_seconds=1)
        monkeypatch.setattr(rig_a3, "Body", HangingBody)
        body = file_part(PNG + b"z" * 9000)
        answer = send(client, monkeypatch, shape(body))
        assert answer.status == 408, answer.body
        assert classes(client) == ["image_request_body_timeout"]
        assert provider.states == ["aborted"] and provider.objects == {}


class TestBrokenBodies:
    @pytest.mark.parametrize(
        "body",
        [
            file_part(PNG)[:-2],
            file_part(PNG) + CLOSING + b"x",
            file_part(PNG) + CLOSING[:-2] + b"\r\n\r\n",
            b"",
        ],
        ids=["cut", "bytes_after", "two_line_ends", "empty"],
    )
    def test_a_broken_body_is_400_with_one_row_and_nothing_staged_stays(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, body: bytes
    ) -> None:
        provider = install(monkeypatch)
        answer = send(client, monkeypatch, shape(body))
        assert (answer.status, answer.json()) == (
            400,
            {"detail": "Invalid multipart data."},
        )
        assert classes(client) == ["image_request_malformed"]
        assert set(provider.states) <= {"aborted"} and provider.objects == {}

    def test_a_client_that_goes_away_mid_file_leaves_no_row_and_no_upload(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        monkeypatch.setattr(rig_a3, "Body", GoneBody)
        answer = send(client, monkeypatch, shape(file_part(PNG + b"z" * 9000)))
        assert answer.status == 400, answer.body
        assert answer.json() == {"detail": "There was an error parsing the body"}
        assert rows(client) == []
        assert provider.states == ["aborted"] and provider.objects == {}

    def test_a_row_that_cannot_be_reserved_aborts_every_upload(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if an exception after the body leaves the parts at the store."""
        provider = install(monkeypatch)

        async def down(*args: Any, **kwargs: Any) -> None:
            raise OSError("database down")

        monkeypatch.setattr(intake_rows, "reserve", down)
        with pytest.raises(OSError, match="database down"):
            send(client, monkeypatch, shape(TWO))
        assert provider.states == ["aborted", "aborted"] and provider.objects == {}

    @pytest.mark.parametrize(
        ("content_type", "body", "status"),
        [
            ("application/json", b'{"a": 1}', 422),
            ("application/x-www-form-urlencoded", b"files=abc", 422),
            ("", b"zz", 422),
            ("multipart/form-data", b"zz", 400),
        ],
        ids=["json", "urlencoded", "no_type", "no_boundary"],
    )
    def test_a_body_that_is_not_our_multipart_has_one_row(
        self,
        client: Any,
        monkeypatch: pytest.MonkeyPatch,
        content_type: str,
        body: bytes,
        status: int,
    ) -> None:
        install(monkeypatch)
        what = Shape(0, {}, content_type=content_type, chunks=(body,))
        answer = send(client, monkeypatch, what)
        assert answer.status == status, answer.body
        assert len(rows(client)) == 1
        if status == 422:
            (error,) = answer.json()["detail"]
            assert (error["type"], error["loc"]) == ("missing", ["body", "files"])
            assert answer.reads >= 1, "the body is read to its end"

    def test_a_text_value_is_never_echoed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(monkeypatch)
        text = (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"\r\n\r\n'
            "MARKER-secret-text\r\n"
        ).encode()
        answer = send(client, monkeypatch, shape(file_part(PNG) + text + CLOSING))
        assert answer.status == 422, answer.body
        (error,) = answer.json()["detail"]
        assert (error["type"], error["loc"]) == ("value_error", ["body", "files", 1])
        assert error["input"] is None and "MARKER" not in answer.body.decode()


class TestBeforeTheFirstByte:
    """Auth, tier, scope, the switch and readiness are decided before the body is read."""

    def test_a_bad_tier_reads_nothing_and_writes_one_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        answer = send(client, monkeypatch, shape(TWO), query="tier=public")
        assert (answer.status, answer.reads) == (400, 0)
        assert classes(client) == ["image_bad_tier"] and provider.staged == []

    def test_a_missing_scope_reads_nothing_and_writes_one_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        with identity([], scope="memory:other"):
            answer = drive(client, monkeypatch, shape(TWO))
        assert (answer.status, answer.reads) == (403, 0)
        assert classes(client) == ["image_scope_missing"] and provider.staged == []

    def test_a_disabled_intake_reads_nothing(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from audittrace.services.image_ingest import policy  # noqa: PLC0415

        current = policy.current

        async def disabled(*, fresh: bool = False) -> Any:
            value = await current(fresh=fresh)
            return type(value)(**{**_fields(value), "enabled": False})

        monkeypatch.setattr(policy, "current", disabled)
        provider = install(monkeypatch)
        answer = send(client, monkeypatch, shape(TWO))
        assert (answer.status, answer.reads) == (503, 0)
        assert classes(client) == ["image_ingest_disabled"] and provider.staged == []

    def test_a_declared_oversize_is_413_even_when_the_handler_would_refuse(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if the handler's own refusal (and row) comes before the 413."""
        install(monkeypatch)
        what = Shape(0, {}, declared=10**9)
        answer = send(client, monkeypatch, what, query="tier=public")
        assert (answer.status, answer.reads) == (413, 0), answer.body
        assert classes(client) == ["image_request_too_large"]


def _fields(value: Any) -> dict[str, Any]:
    import dataclasses  # noqa: PLC0415

    return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}


class TestStoreFailures:
    @pytest.mark.parametrize("call", ["open", "write", "commit"])
    def test_one_file_is_lost_and_the_others_are_stored(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, call: str
    ) -> None:
        provider = install(monkeypatch)
        provider.failures[call] = 1
        answer = send(client, monkeypatch, shape(TWO))
        assert answer.status == 202, answer.body
        items = answer.json()["items"]
        assert [(i["status"], i["code"]) for i in items] == [
            ("failed", "image_pipeline_unavailable"),
            ("pending_scan", None),
        ]
        assert len(provider.objects) == 1
        assert sorted(classes(client), key=str) == [None, "image_pipeline_unavailable"]

    @pytest.mark.parametrize("call", ["open", "write", "commit"])
    def test_the_row_of_a_lost_file_is_marked_failed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, call: str
    ) -> None:
        """Breaks if the database says ``pending_scan`` while the answer says failed."""
        provider = install(monkeypatch)
        provider.failures[call] = 1
        answer = send(client, monkeypatch, shape(TWO))
        lost, kept = answer.json()["items"]
        states = item_states(client)
        assert states == {
            lost["image_id"]: "failed",
            kept["image_id"]: "pending_scan",
        }

    def test_every_file_lost_is_503(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = install(monkeypatch)
        provider.failures["open"] = 2
        answer = send(client, monkeypatch, shape(TWO))
        assert (answer.status, provider.objects) == (503, {})
        assert classes(client) == ["image_pipeline_unavailable"] * 2, "one row a file"


class TestNoTempFile:
    def test_no_temporary_file_is_made_for_a_body_over_the_spool_threshold(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if the framework parses the body again (it spools every file part)."""
        install(monkeypatch)

        def forbidden(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a temporary file was made")

        for name in ("SpooledTemporaryFile", "NamedTemporaryFile", "TemporaryFile"):
            monkeypatch.setattr(tempfile, name, forbidden)
        monkeypatch.setattr(tempfile, "mkstemp", forbidden)
        monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", forbidden)
        big = PNG + b"\x00" * (3 * 1024 * 1024)
        answer = send(client, monkeypatch, shape(file_part(big) + CLOSING, piece=65536))
        assert answer.status == 202, answer.body


def test_the_route_declares_no_form_parameter(client: Any) -> None:
    """Breaks if a File() or Form() parameter returns: the framework would parse again."""
    from audittrace.routes.memory_images import upload  # noqa: PLC0415

    (route,) = [r for r in upload.router.routes if getattr(r, "path", "") == "/images"]
    assert route.body_field is None
    assert PATH == "/memory/images"
    schema = client.app.openapi()["paths"][PATH]["post"]["requestBody"]
    assert schema["content"]["multipart/form-data"]["schema"]["required"] == ["files"]
    json.dumps(schema)
