"""IMAGES-AUDITED W-IMG-1 round 3 -- the CLASS behind review r1 B4 / r2 B4-r2.

Rule: a call of ``POST /v1/images/generations`` leaves exactly ONE ``interactions`` row, a
closed ``failure_class`` on failure, and an image is never relayed without its row.

Shapes (the reviewer's 28, reused): caller bodies that parse but cannot be stored or sent
(a lone surrogate in the prompt, the model, an unknown field, ``metadata``); upstream 200
bodies whose text cannot be stored; plus the route-level last resort for any exception.

Neuters (each alone, recorded in the build record): drop ``encodable`` from the route ->
``TestB4r2CallerText``; move the upstream encode back out of the classified region ->
``test_the_upstream_encode_is_classified``; drop the revised-prompt encode check ->
``TestB4r2UpstreamText``; remove the last resort (``except Exception`` -> ``except
ImagesError``) -> ``TestLastResort``; store ``str(exc)`` in the last-resort detail ->
``test_the_last_resort_never_stores_exception_text``.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from audittrace.services.images import request as images_request
from audittrace.services.images import upstream as images_upstream
from audittrace.services.images.errors import FAILURE_CLASSES, ImagesError
from audittrace.services.images.response_digest import digest_response
from tests._evidence_rig import all_rows
from tests._images_rig import (
    JPEG,
    FakeUpstream,
    good_request,
    image_body,
    images_env,
    ok,
    post_images,
)

LONE = "\ud800"
B64 = base64.b64encode(JPEG).decode()
GOOD = json.dumps(good_request()).encode()

CALLER_SHAPES: dict[str, bytes] = {
    "nested_caller": b"[" * 200000 + b"]" * 200000,
    "lone_surrogate_prompt": b'{"model":"flux","prompt":"\\ud800","n":1,"size":"1024x1024"}',
    "lone_surrogate_model": b'{"model":"\\ud800","prompt":"p","n":1,"size":"1024x1024"}',
    "lone_surrogate_unknown_field": b'{"model":"flux","prompt":"p","x":"\\ud800"}',
    "lone_surrogate_metadata": b'{"model":"flux","prompt":"p","metadata":{"project":"\\udfff"}}',
    "lone_surrogate_key": b'{"model":"flux","prompt":"p","\\ud800":1}',
    "invalid_utf8": b'{"model":"flux","prompt":"\xff\xfe"}',
    "huge_int_n": b'{"model":"flux","prompt":"p","n":1' + b"0" * 5000 + b"}",
    "huge_int_unknown": b'{"model":"flux","prompt":"p","x":1' + b"0" * 4000 + b"}",
    "huge_float_n": b'{"model":"flux","prompt":"p","n":1e999}',
    "nan_unknown": b'{"model":"flux","prompt":"p","x":NaN}',
    "duplicate_keys": b'{"model":"flux","model":"nope","prompt":"p"}',
    "toplevel_list": b"[1,2]",
    "toplevel_string": b'"x"',
    "toplevel_null": b"null",
    "toplevel_number": b"123",
    "size_unhashable": b'{"model":"flux","prompt":"p","size":{"a":[1]}}',
    "empty_body": b"",
}


def _data(item: str, usage: str = "") -> bytes:
    """A 200 body: ``data`` holds ``item``; ``usage`` (raw JSON) is appended when given."""
    tail = f',"usage":{usage}' if usage else ""
    return f'{{"data":[{item}]{tail}}}'.encode()


_IMG = f'"b64_json":"{B64}"'

UPSTREAM_SHAPES: dict[str, bytes] = {
    "nested_upstream": b'{"data":' + b"[" * 200000 + b"]" * 200000 + b"}",
    "b64_not_string": b'{"data":[{"b64_json":123}]}',
    "b64_list": b'{"data":[{"b64_json":["x"]}]}',
    "b64_non_ascii": '{"data":[{"b64_json":"éééé"}]}'.encode(),
    "toplevel_list": b"[]",
    "invalid_utf8": b'{"data":"\xff"}',
    "huge_int_usage": _data("{" + _IMG + "}", '{"prompt_tokens":1' + "0" * 5000 + "}"),
    "huge_float_usage": _data("{" + _IMG + "}", '{"prompt_tokens":1e999}'),
    "lone_surrogate_revised": _data("{" + _IMG + ',"revised_prompt":"\\ud800"}'),
    "data_item_not_dict": b'{"data":[1]}',
    "duplicate_data_keys": f'{{"data":[],"data":[{{{_IMG}}}]}}'.encode(),
}


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> Any:
    with FakeUpstream() as fake:
        with images_env(
            monkeypatch, images_url=fake.base_url, images_api_key="provider-key"
        ):
            yield fake


@pytest.fixture
def tolerant(app: Any) -> Any:
    """A client that turns an escaped exception into a 500 instead of re-raising it, so a
    missing last resort fails the row assertion, not the transport."""
    from fastapi.testclient import TestClient

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


async def assert_one_row(response: Any) -> Any:
    rows = await all_rows()
    assert len(rows) == 1, (response.status_code, len(rows))
    row = rows[0]
    if row.status == "failed":
        assert row.failure_class in FAILURE_CLASSES
        assert response.status_code >= 400
    else:
        assert response.status_code == 200
    return row


def code_of(response: Any) -> str:
    code: str = response.json()["error"]["code"]
    return code


class TestB4r2CallerText:
    """Valid JSON whose text cannot be encoded is a 400 ``images_bad_request`` with one
    failed row, whichever field holds it; the upstream is never called and the raw text is
    never stored."""

    @pytest.mark.parametrize(
        "name",
        [
            "lone_surrogate_prompt",
            "lone_surrogate_model",
            "lone_surrogate_unknown_field",
            "lone_surrogate_metadata",
            "lone_surrogate_key",
        ],
    )
    async def test_a_lone_surrogate_anywhere_is_a_400_with_one_row(
        self, name: str, tolerant: Any, served: FakeUpstream
    ) -> None:
        response = post_images(tolerant, raw=CALLER_SHAPES[name])
        assert response.status_code == 400
        assert code_of(response) == "images_bad_request"
        row = await assert_one_row(response)
        assert (row.status, row.failure_class) == ("failed", "images_bad_request")
        assert served.requests == []
        stored = f"{row.question}|{row.model}|{row.error_detail}|{row.answer}"
        assert "\ud800" not in stored and "\udfff" not in stored

    async def test_a_lone_surrogate_with_a_session_header_is_a_400(
        self, tolerant: Any, served: FakeUpstream
    ) -> None:
        response = post_images(
            tolerant,
            raw=CALLER_SHAPES["lone_surrogate_prompt"],
            headers={"X-Session-Id": "console-session-1"},
        )
        assert response.status_code == 400
        row = await assert_one_row(response)
        assert row.failure_class == "images_bad_request"

    def test_encodable_is_true_for_text_and_false_for_a_surrogate(self) -> None:
        assert images_request.encodable({"prompt": "é 日本 🙂", "k": [1, {"a": None}]})
        assert not images_request.encodable({"prompt": LONE})
        assert not images_request.encodable({LONE: 1})
        assert not images_request.encodable(_deep(100_000))

    def test_the_nul_walk_visits_each_string_once_on_adversarial_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Structural linearity (no wall clock): one NUL test per string value and key."""
        seen: list[int] = []
        real = images_request.has_nul

        def spy(text: str) -> bool:
            seen.append(len(text))
            return real(text)

        monkeypatch.setattr(images_request, "has_nul", spy)
        assert images_request.encodable({"p": "\\" * 300_000})
        assert sorted(seen) == [1, 300_000]  # the key and the value: each once
        seen.clear()
        nested: Any = ["leaf", {"k": "v"}]
        for _ in range(400):
            nested = [nested, "s"]
        assert images_request.encodable({"deep": nested})
        # 400 "s" + "leaf" + key "k" + value "v" + the top key "deep" = 404 tests.
        assert len(seen) == 404

    def test_the_nul_walk_reaches_keys_and_nested_lists(self) -> None:
        assert not images_request.encodable({"\x00": 1})
        assert not images_request.encodable({"a": [[["x\x00"]]]})
        assert not images_request.encodable({"a": [{"b": {"\x00": 1}}]})


def _deep(depth: int) -> Any:
    node: Any = []
    for _ in range(depth):
        node = [node]
    return node


class TestUpstreamEncodeIsClassified:
    async def test_the_upstream_encode_is_classified(
        self, served: FakeUpstream
    ) -> None:
        import httpx

        route = _route(served)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ImagesError) as caught:
                await images_upstream.generate(
                    client, route, {"prompt": LONE}, timeout_s=2.0, max_bytes=1024
                )
        assert caught.value.failure_class == "images_bad_request"
        assert caught.value.status == 400
        assert LONE not in caught.value.error_detail
        assert served.requests == []


def _route(served: FakeUpstream) -> Any:
    from audittrace.config import get_settings
    from audittrace.services.images.route import resolve_route

    return resolve_route("flux", get_settings())


class TestB4r2UpstreamText:
    async def test_a_revised_prompt_that_cannot_be_stored_is_a_502_not_relayed(
        self, tolerant: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(UPSTREAM_SHAPES["lone_surrogate_revised"])
        response = post_images(tolerant, good_request())
        assert response.status_code == 502
        assert code_of(response) == "images_bad_upstream_body"
        assert B64 not in response.text
        row = await assert_one_row(response)
        assert (row.status, row.failure_class) == ("failed", "images_bad_upstream_body")
        assert row.output_media is None
        assert "\ud800" not in f"{row.answer}|{row.error_detail}"

    def test_digest_refuses_unstorable_text_directly(self) -> None:
        with pytest.raises(ImagesError) as caught:
            digest_response(UPSTREAM_SHAPES["lone_surrogate_revised"])
        assert caught.value.failure_class == "images_bad_upstream_body"

    def test_digest_accepts_real_unicode_text(self) -> None:
        body = image_body(JPEG, revised="un phare 🙂 日本")
        assert digest_response(body).revised_prompt == "un phare 🙂 日本"


class TestLastResort:
    """Any exception the route did not foresee writes ONE failed row with an EXISTING
    closed class and answers the mapped status; the image (if any) is not relayed."""

    async def test_an_exception_before_the_upstream_call(
        self, tolerant: Any, served: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(_payload: Any, _settings: Any) -> None:
            raise KeyError("caller-secret-text-123")

        monkeypatch.setattr(images_request, "validate", boom)
        response = post_images(tolerant, good_request())
        assert response.status_code == 502
        assert code_of(response) == "images_upstream_error"
        assert "caller-secret-text-123" not in response.text
        row = await assert_one_row(response)
        assert (row.status, row.failure_class) == ("failed", "images_upstream_error")
        assert served.requests == []

    async def test_an_exception_after_the_upstream_answered_does_not_relay_the_image(
        self, tolerant: Any, served: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from audittrace.routes import images as route_module

        def boom(_body: bytes) -> None:
            raise ZeroDivisionError("caller-secret-text-456")

        monkeypatch.setattr(route_module, "digest_response", boom)
        response = post_images(tolerant, good_request())
        assert response.status_code == 502
        assert B64 not in response.text
        row = await assert_one_row(response)
        assert (row.status, row.failure_class) == ("failed", "images_upstream_error")
        assert row.output_media is None
        assert len(served.requests) == 1

    async def test_the_last_resort_never_stores_exception_text(
        self, tolerant: Any, served: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(_payload: Any, _settings: Any) -> None:
            raise ValueError("caller-secret-text-789")

        monkeypatch.setattr(images_request, "validate", boom)
        response = post_images(tolerant, good_request())
        row = await assert_one_row(response)
        assert row.error_detail == "unclassified failure: ValueError"
        assert "caller-secret-text-789" not in f"{row.error_detail}|{response.text}"

    async def test_a_failing_success_row_write_leaves_a_failed_row_and_no_image(
        self, tolerant: Any, served: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from audittrace.routes import images as route_module

        real = route_module._write_failed_row
        calls: list[str | None] = []

        async def flaky_success(**_kwargs: Any) -> None:
            calls.append(None)
            raise RuntimeError("row store hiccup")

        async def spy_failed(**kwargs: Any) -> None:
            calls.append(kwargs["error"].failure_class)
            await real(**kwargs)

        monkeypatch.setattr(route_module, "_write_success_row", flaky_success)
        monkeypatch.setattr(route_module, "_write_failed_row", spy_failed)
        response = post_images(tolerant, good_request())
        assert calls == [None, "images_upstream_error"]
        assert B64 not in response.text
        row = await assert_one_row(response)
        assert row.failure_class == "images_upstream_error"


class TestEveryShapeLeavesExactlyOneRow:
    """The reviewer's 28 shapes (17 caller, 11 upstream) through the real route: never a 500
    (an escaped exception), exactly one row, a closed class or a 200 success row."""

    @pytest.mark.parametrize("name", list(CALLER_SHAPES))
    async def test_caller_shape(
        self, name: str, tolerant: Any, served: FakeUpstream
    ) -> None:
        response = post_images(tolerant, raw=CALLER_SHAPES[name])
        assert response.status_code != 500
        await assert_one_row(response)

    @pytest.mark.parametrize("name", list(UPSTREAM_SHAPES))
    async def test_upstream_shape(
        self, name: str, tolerant: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(UPSTREAM_SHAPES[name])
        response = post_images(tolerant, raw=GOOD)
        assert response.status_code != 500
        await assert_one_row(response)
