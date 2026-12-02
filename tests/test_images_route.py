"""IMAGES-AUDITED W-IMG-1 -- ``POST /v1/images/generations`` through the real route.

Every case goes through ``create_app()`` (the lifespan builds the route's shared client)
and a REAL loopback upstream (``tests/_images_rig.py``). Statuses and failure classes are
asserted EXACTLY; every call must leave exactly ONE ``interactions`` row.

Effective ACs (gate r3 O1): AC1 failed row ``images_not_configured`` (501); AC2 body
byte-identical, upstream 4xx per AC-C4a; AC3 hashes in ``output_media``, ``answer`` is the
revised prompt or ``""``; AC5 limits; AC6 routing through the shared matcher (A4); S2/S3/S4
closed failure set, S5 pseudonym, S6 metric labels, S9 forced ``b64_json``; AC-C4a/b;
AC-B1e (server half); AC-A3; O7 unset key env fails closed.

Neuters (each alone, recorded in the build record): N1 ignore ``images_url`` -> AC1 cells;
N2 relay upstream 4xx unchanged -> AC-C4a; N3 trust the declared type instead of the magic
bytes -> ``test_the_mime_is_read_from_the_bytes``; N4 store base64 in the row ->
``test_no_row_column_holds_the_image``; N5 copy-paste matcher -> ``test_the_shared_matcher_
picks_the_route``; N6 send without the key header on an unset env -> ``test_an_unset_key_env_
fails_closed``; N7 drop the stream cap -> ``test_a_response_past_the_cap_is_refused``; N8
raw ``sub`` as ``user`` -> ``test_the_user_field_is_a_pseudonym``; N9 drop
``bound_message_id`` -> ``test_the_message_id_reaches_every_row``.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

import bff.config
from audittrace import config
from audittrace.services.images import upstream as images_upstream
from audittrace.services.images.errors import FAILURE_CLASSES
from tests._evidence_rig import all_rows
from tests._images_rig import (
    FORMATS,
    JPEG,
    OTHER,
    USER,
    Answer,
    FakeUpstream,
    good_request,
    image_body,
    images_env,
    ok,
    post_images,
    sha256,
)


async def one_row() -> Any:
    rows = await all_rows()
    assert len(rows) == 1, [(r.id, r.status, r.failure_class) for r in rows]
    return rows[0]


def error_of(response: Any) -> dict[str, Any]:
    error: dict[str, Any] = response.json()["error"]
    return error


@pytest.fixture
def upstream() -> Any:
    with FakeUpstream() as fake:
        yield fake


@pytest.fixture
def served(upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The default image upstream configured (``images_url`` + a key)."""
    with images_env(
        monkeypatch, images_url=upstream.base_url, images_api_key="provider-key"
    ):
        yield upstream


class TestAC1RouteExistsOnlyWhenConfigured:
    async def test_unconfigured_is_an_explicit_501_with_a_failed_row(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with images_env(monkeypatch):
            response = post_images(client, good_request())
        assert response.status_code == 501
        error = error_of(response)
        assert error["code"] == "images_not_configured"
        assert error["type"] == "not_supported"
        assert error["status"] == 501
        row = await one_row()
        assert (row.status, row.failure_class, row.event_class) == (
            "failed",
            "images_not_configured",
            "image_gen",
        )
        assert row.output_media is None
        assert row.user_id == USER

    async def test_configured_calls_the_upstream_once(
        self, client: Any, served: FakeUpstream
    ) -> None:
        assert post_images(client, good_request()).status_code == 200
        assert len(served.requests) == 1
        assert served.requests[0]["path"] == "/v1/images/generations"


class TestAC2PassThrough:
    async def test_the_body_is_relayed_byte_for_byte(
        self, client: Any, served: FakeUpstream
    ) -> None:
        body = image_body(JPEG, revised="a lighthouse, painted")
        served.respond = lambda _i: ok(body)
        response = post_images(client, good_request())
        assert response.status_code == 200
        assert response.content == body
        assert response.headers["content-type"] == "application/json"

    async def test_the_upstream_receives_the_forced_and_the_forwarded_fields(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request(quality="hd", seed=7))
        sent = json.loads(served.requests[0]["body"])
        assert sent["response_format"] == "b64_json"  # S9: set when the client omits it
        assert sent["quality"] == "hd" and sent["seed"] == 7  # unknown fields forwarded
        assert sent["model"] == "flux" and sent["prompt"] == "a lighthouse at dusk"

    async def test_the_user_field_is_a_pseudonym(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request(user="someone@example.org"))
        sent = json.loads(served.requests[0]["body"])
        assert sent["user"] == sha256(USER.encode())[:16]
        assert USER not in json.dumps(sent) and "example.org" not in json.dumps(sent)

    async def test_size_defaults_to_the_first_allowed_size(
        self, client: Any, served: FakeUpstream
    ) -> None:
        body = good_request()
        del body["size"]
        post_images(client, body)
        assert json.loads(served.requests[0]["body"])["size"] == "1024x1024"


class TestAC3AuditRow:
    @pytest.mark.parametrize("mime", sorted(FORMATS))
    async def test_the_row_names_the_image_by_hash_mime_and_size(
        self, client: Any, served: FakeUpstream, mime: str
    ) -> None:
        raw = FORMATS[mime]
        served.respond = lambda _i: ok(image_body(raw, revised="revised text"))
        assert post_images(client, good_request()).status_code == 200
        row = await one_row()
        assert (row.status, row.event_class, row.failure_class) == (
            "success",
            "image_gen",
            None,
        )
        assert row.question == "a lighthouse at dusk"
        assert row.answer == "revised text"
        assert (row.prompt_tokens, row.completion_tokens) == (0, 0)
        assert row.output_media == json.dumps(
            {
                "images": [
                    {"index": 0, "mime": mime, "bytes": len(raw), "sha256": sha256(raw)}
                ],
                "upstream_host": served.host,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    async def test_an_empty_revised_prompt_is_an_empty_answer(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request())
        assert (await one_row()).answer == ""

    async def test_usage_is_recorded_when_the_upstream_returns_it(
        self, client: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(
            image_body(JPEG, usage={"input_tokens": 11, "output_tokens": 5})
        )
        post_images(client, good_request())
        row = await one_row()
        assert (row.prompt_tokens, row.completion_tokens) == (11, 5)

    async def test_the_mime_is_read_from_the_bytes(
        self, client: Any, served: FakeUpstream
    ) -> None:
        """The upstream declares a type nowhere; a PNG is a PNG whatever it is called."""
        served.respond = lambda _i: (
            200,
            {"content-type": "image/jpeg"},
            image_body(FORMATS["image/png"]),
        )
        post_images(client, good_request())
        assert (
            json.loads((await one_row()).output_media)["images"][0]["mime"]
            == "image/png"
        )

    async def test_no_row_column_holds_the_image(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request())
        row = await one_row()
        encoded = base64.b64encode(JPEG).decode()
        for column in row.__table__.columns.keys():
            value = str(getattr(row, column))
            assert encoded[:32] not in value, column
            assert JPEG[:16].hex() not in value, column


class TestAC5Limits:
    @pytest.mark.parametrize(
        ("over", "param"),
        [
            ({"n": 2}, "n"),
            ({"n": 0}, "n"),
            ({"n": True}, "n"),
            ({"n": "1"}, "n"),
            ({"size": "512x512"}, "size"),
            ({"size": 1024}, "size"),
            ({"response_format": "url"}, "response_format"),
            ({"prompt": ""}, "prompt"),
            ({"prompt": 7}, "prompt"),
            ({"model": ""}, "model"),
        ],
    )
    async def test_a_request_outside_the_limits_is_a_400_with_a_row(
        self, client: Any, served: FakeUpstream, over: dict[str, Any], param: str
    ) -> None:
        response = post_images(client, good_request(**over))
        assert response.status_code == 400
        error = error_of(response)
        assert (error["code"], error["param"], error["type"]) == (
            "images_bad_request",
            param,
            "invalid_request_error",
        )
        row = await one_row()
        assert (row.status, row.failure_class) == ("failed", "images_bad_request")
        assert served.requests == []

    async def test_an_overlong_prompt_is_stored_as_its_hash_never_as_text(
        self, client: Any, served: FakeUpstream
    ) -> None:
        prompt = "p" * 2001
        response = post_images(client, good_request(prompt=prompt))
        assert response.status_code == 400
        row = await one_row()
        assert row.question == ""
        assert json.loads(row.error_detail) == {
            "prompt_chars": 2001,
            "prompt_sha256": sha256(prompt.encode()),
        }
        assert prompt not in response.text and prompt not in str(row.error_detail)

    @pytest.mark.parametrize("raw", [b"{", b"[1, 2]", b'"text"'])
    async def test_a_body_that_is_not_a_json_object_is_a_400(
        self, client: Any, served: FakeUpstream, raw: bytes
    ) -> None:
        response = post_images(client, raw=raw)
        assert response.status_code == 400
        assert error_of(response)["code"] == "images_bad_request"
        assert (await one_row()).failure_class == "images_bad_request"

    async def test_the_n_cap_is_the_setting(
        self, client: Any, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upstream.respond = lambda _i: ok(image_body(JPEG, JPEG))
        with images_env(monkeypatch, images_url=upstream.base_url, images_max_n="2"):
            assert post_images(client, good_request(n=2)).status_code == 200
            assert post_images(client, good_request(n=3)).status_code == 400


class TestACC4aUpstreamFailures:
    @pytest.mark.parametrize("status", [400, 404, 408, 409, 422, 429, 499])
    async def test_an_upstream_4xx_is_a_400_rejected(
        self, client: Any, served: FakeUpstream, status: int
    ) -> None:
        served.respond = lambda _i: (status, {}, b"provider says no")
        response = post_images(client, good_request())
        assert response.status_code == 400
        assert error_of(response)["code"] == "images_upstream_rejected"
        assert "provider says no" not in response.text
        row = await one_row()
        assert (row.status, row.failure_class) == ("failed", "images_upstream_rejected")
        assert row.error_detail.startswith(f"status={status}: ")

    @pytest.mark.parametrize("status", [401, 403])
    async def test_an_upstream_auth_failure_is_never_a_401_to_the_caller(
        self, client: Any, served: FakeUpstream, status: int
    ) -> None:
        served.respond = lambda _i: (status, {}, b"bad key")
        response = post_images(client, good_request())
        assert response.status_code == 502
        assert error_of(response)["code"] == "images_upstream_auth"
        assert (await one_row()).failure_class == "images_upstream_auth"

    @pytest.mark.parametrize("status", [500, 502, 503, 302])
    async def test_an_upstream_5xx_or_redirect_is_a_502(
        self, client: Any, served: FakeUpstream, status: int
    ) -> None:
        served.respond = lambda _i: (status, {}, b"boom")
        response = post_images(client, good_request())
        assert response.status_code == 502
        assert error_of(response)["code"] == "images_upstream_error"
        assert (await one_row()).failure_class == "images_upstream_error"

    async def test_an_unreachable_upstream_is_a_502(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with FakeUpstream() as gone:
            url = gone.base_url
        with images_env(monkeypatch, images_url=url):
            response = post_images(client, good_request())
        assert response.status_code == 502
        assert error_of(response)["code"] == "images_upstream_error"
        assert (await one_row()).error_detail.startswith("upstream request failed: ")

    async def test_no_answer_in_time_is_a_504(
        self, client: Any, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def stall(_i: int) -> Answer:
            upstream.hold.wait(10)
            return ok(image_body(JPEG))

        upstream.respond = stall
        with images_env(
            monkeypatch, images_url=upstream.base_url, images_upstream_timeout_s="0.3"
        ):
            response = post_images(client, good_request())
        assert response.status_code == 504
        assert error_of(response)["code"] == "images_upstream_timeout"
        assert (await one_row()).failure_class == "images_upstream_timeout"

    async def test_a_response_past_the_cap_is_refused(
        self, client: Any, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Streamed with no content-length: only counting the read can stop it."""
        upstream.respond = lambda _i: (
            200,
            {"content-type": "application/json", "transfer-encoding": "chunked"},
            image_body(JPEG),
        )
        with images_env(
            monkeypatch, images_url=upstream.base_url, images_max_response_bytes="500"
        ):
            response = post_images(client, good_request())
        assert response.status_code == 502
        assert error_of(response)["code"] == "images_response_too_large"
        assert (await one_row()).failure_class == "images_response_too_large"

    @pytest.mark.parametrize(
        "body",
        [
            b"not json",
            b'{"data": []}',
            b'{"data": [{"url": "http://x/y.png"}]}',
            b'{"data": [{"b64_json": "!!not-base64!!"}]}',
            image_body(b"GIF89a" + b"\x00" * 64),
            b"[]",
        ],
        ids=[
            "not_json",
            "empty_data",
            "url_only",
            "bad_base64",
            "not_jpeg_png_webp",
            "list",
        ],
    )
    async def test_a_2xx_body_that_is_no_image_is_a_502(
        self, client: Any, served: FakeUpstream, body: bytes
    ) -> None:
        served.respond = lambda _i: ok(body)
        response = post_images(client, good_request())
        assert response.status_code == 502
        assert error_of(response)["code"] == "images_bad_upstream_body"
        row = await one_row()
        assert (row.status, row.failure_class) == ("failed", "images_bad_upstream_body")
        assert row.output_media is None


class TestA4ANonSuccessBodyIsTruncatedAtTheReadLimit:
    """Review r1 A4: ``upstream._read`` keeps only the prefix of a non-2xx body past the
    limit. Neuter: append the whole chunk -> RED."""

    async def test_a_body_past_the_limit_keeps_only_the_prefix(self) -> None:
        response = httpx.Response(500, content=b"a" * 100 + b"b" * 100)
        assert await images_upstream._read(response, 150, truncate=True) == (
            b"a" * 100 + b"b" * 50
        )


class TestB4ACraftedBodyStillLeavesOneRow:
    """Audit integrity (review r1 B4): a body that makes ``json`` raise something other than
    ``ValueError`` (deep nesting -> ``RecursionError``) must still leave exactly ONE row with
    the right class, never a 500 without a row. Neuters: catch only ``ValueError`` in
    ``routes/images.py`` (caller body) -> ``test_a_deeply_nested_caller_body_is_a_400``
    RED; catch only ``ValueError`` in ``response_digest.py`` ->
    ``test_a_deeply_nested_upstream_body_is_a_502`` RED."""

    DEPTH = 200_000

    async def test_a_deeply_nested_caller_body_is_a_400(
        self, client: Any, served: FakeUpstream
    ) -> None:
        raw = b"[" * self.DEPTH + b"]" * self.DEPTH
        response = post_images(client, raw=raw)
        assert response.status_code == 400
        assert error_of(response)["code"] == "images_bad_request"
        row = await one_row()
        assert (row.status, row.failure_class) == ("failed", "images_bad_request")
        assert served.requests == []

    async def test_a_deeply_nested_upstream_body_is_a_502(
        self, client: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(
            b'{"data":' + b"[" * self.DEPTH + b"]" * self.DEPTH + b"}"
        )
        response = post_images(client, good_request())
        assert response.status_code == 502
        assert error_of(response)["code"] == "images_bad_upstream_body"
        row = await one_row()
        assert (row.status, row.failure_class) == ("failed", "images_bad_upstream_body")
        assert row.output_media is None


class TestACC4bTheFailureSetIsClosed:
    def test_the_set_is_the_eight_names(self) -> None:
        assert FAILURE_CLASSES == {
            "images_not_configured",
            "images_bad_request",
            "images_upstream_auth",
            "images_upstream_rejected",
            "images_upstream_error",
            "images_upstream_timeout",
            "images_response_too_large",
            "images_bad_upstream_body",
        }
        assert max(map(len, FAILURE_CLASSES)) <= 32  # interactions.failure_class width

    async def test_the_row_writer_refuses_a_ninth_code(self, client: Any) -> None:
        from fastapi import Request

        from audittrace.identity import sentinel_user_context
        from audittrace.routes import images

        scope = {"type": "http", "headers": [], "method": "POST", "path": "/"}
        with pytest.raises(ValueError, match="unknown images failure_class"):
            await images._store_row(
                project="default",
                request=Request(scope),
                user=sentinel_user_context(),
                model="m",
                session_id=None,
                started=0.0,
                question="",
                answer="",
                prompt_tokens=0,
                completion_tokens=0,
                failure_class="images_a_ninth_code",
                error_detail=None,
                output_media=None,
            )
        assert await all_rows() == []


class TestAC6Routing:
    def routes(self, **prefixes: tuple[FakeUpstream, str]) -> str:
        return json.dumps(
            {
                p: {"base_url": f.base_url, "api_key_env": env}
                for p, (f, env) in prefixes.items()
            }
        )

    async def test_the_prefix_picks_the_upstream_and_its_own_key(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with FakeUpstream() as default, FakeUpstream() as pro:
            monkeypatch.setenv("IMG_PRO_KEY", "pro-provider-key")
            with images_env(
                monkeypatch,
                images_url=default.base_url,
                images_api_key="default-key",
                images_routes=self.routes(**{"img-pro": (pro, "IMG_PRO_KEY")}),
            ):
                assert (
                    post_images(client, good_request(model="IMG-pro-1")).status_code
                    == 200
                )
                assert (
                    post_images(client, good_request(model="flux")).status_code == 200
                )
            assert len(pro.requests) == 1 and len(default.requests) == 1
            assert (
                pro.requests[0]["headers"]["authorization"] == "Bearer pro-provider-key"
            )
            assert (
                default.requests[0]["headers"]["authorization"] == "Bearer default-key"
            )
        hosts = {json.loads(r.output_media)["upstream_host"] for r in await all_rows()}
        assert len(hosts) == 2

    async def test_the_shared_matcher_picks_the_route(
        self, client: Any, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A copy-pasted matcher would not be this attribute: the patch would not exist
        (AttributeError) or would not be used (the spy would stay empty)."""
        calls: list[tuple[str, dict[str, str], str]] = []

        def spy(model: str, routes: dict[str, str], default: str) -> str:
            calls.append((model, routes, default))
            return ""

        monkeypatch.setattr(
            "audittrace.services.images.route.resolve_chat_upstream", spy
        )
        with images_env(
            monkeypatch,
            images_url=upstream.base_url,
            images_routes=self.routes(**{"img-pro": (upstream, "")}),
        ):
            assert (
                post_images(client, good_request(model="img-pro-1")).status_code == 200
            )
        assert calls and calls[0] == ("img-pro-1", {"img-pro": "img-pro"}, "")

    async def test_the_metric_label_is_the_prefix_never_the_callers_model(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "audittrace.routes.images.record_generation",
            lambda route, status: seen.append((route, status)),
        )
        with FakeUpstream() as pro, FakeUpstream() as default:
            with images_env(
                monkeypatch,
                images_url=default.base_url,
                images_routes=self.routes(**{"img-pro": (pro, "")}),
            ):
                post_images(client, good_request(model="IMG-pro-EXTRA-secret-name"))
                post_images(client, good_request(model="flux"))
                post_images(client, good_request(model="flux", n=9))
        assert seen == [
            ("img-pro", "success"),
            ("default", "success"),
            ("default", "images_bad_request"),
        ]


class TestO7AnUnsetKeyEnvFailsClosed:
    @pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
    async def test_an_unset_key_env_fails_closed(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, value: str | None
    ) -> None:
        with FakeUpstream() as pro:
            if value is None:
                monkeypatch.delenv("IMG_PRO_KEY", raising=False)
            else:
                monkeypatch.setenv("IMG_PRO_KEY", value)
            routes = json.dumps(
                {"img-pro": {"base_url": pro.base_url, "api_key_env": "IMG_PRO_KEY"}}
            )
            with images_env(monkeypatch, images_routes=routes):
                response = post_images(client, good_request(model="img-pro-1"))
            assert response.status_code == 501
            assert error_of(response)["code"] == "images_not_configured"
            assert pro.requests == []
        assert (await one_row()).failure_class == "images_not_configured"

    async def test_the_default_route_without_a_key_sends_no_authorization(
        self, client: Any, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with images_env(monkeypatch, images_url=upstream.base_url):
            assert post_images(client, good_request()).status_code == 200
        assert "authorization" not in upstream.requests[0]["header_names"]

    async def test_a_prefixed_route_that_names_no_key_env_is_keyless(
        self, client: Any, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        routes = json.dumps({"img-pro": {"base_url": upstream.base_url}})
        with images_env(monkeypatch, images_routes=routes):
            assert (
                post_images(client, good_request(model="img-pro-1")).status_code == 200
            )
        assert "authorization" not in upstream.requests[0]["header_names"]


class TestACB1eServerHalf:
    """The id is BOUND (``bound_message_id``) and read by ``_persist_interaction``; the
    route never reads the header itself."""

    @pytest.mark.parametrize(
        "case",
        ["success", "bad_request", "not_configured", "timeout"],
    )
    async def test_the_message_id_reaches_every_row(
        self,
        client: Any,
        upstream: FakeUpstream,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
    ) -> None:
        env: dict[str, str] = {"images_url": upstream.base_url}
        body = good_request()
        if case == "bad_request":
            body["n"] = 5
        if case == "not_configured":
            env = {}
        if case == "timeout":
            env["images_upstream_timeout_s"] = "0.3"
            upstream.respond = lambda _i: (upstream.hold.wait(10), ok(b"{}"))[1]
        with images_env(monkeypatch, **env):
            post_images(client, body, headers={"X-AuditTrace-Message-Id": "m-1"})
        assert (await one_row()).client_message_id == "m-1"

    async def test_an_unresolved_template_never_fails_the_call(
        self, client: Any, served: FakeUpstream, caplog: pytest.LogCaptureFixture
    ) -> None:
        template = "{{LIBRECHAT_BODY_MESSAGEID}}"
        with caplog.at_level(logging.WARNING):
            response = post_images(
                client, good_request(), headers={"X-AuditTrace-Message-Id": template}
            )
        assert response.status_code == 200
        assert (await one_row()).client_message_id is None
        warned = [
            r for r in caplog.records if r.getMessage() == "message_id.header_rejected"
        ]
        assert len(warned) == 1
        assert warned[0].header_length == len(template)  # type: ignore[attr-defined]
        assert template not in caplog.text

    async def test_the_id_does_not_outlive_the_request(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request(), headers={"X-AuditTrace-Message-Id": "m-1"})
        post_images(client, good_request())
        ids = [
            r.client_message_id for r in sorted(await all_rows(), key=lambda r: r.id)
        ]
        assert ids == ["m-1", None]


class TestAS5TheUpstreamKeyAndTheCaller:
    async def test_the_session_id_binds_to_the_row(
        self, client: Any, served: FakeUpstream
    ) -> None:
        post_images(client, good_request(), headers={"X-Session-Id": "console-sess-9"})
        assert (await one_row()).session_id == "console-sess-9"


class TestACA3TheImageTimeoutIsBelowTheBffs:
    def test_the_image_default_is_strictly_lower(self) -> None:
        assert (
            config.Settings.model_fields["images_upstream_timeout_s"].default
            < bff.config.Settings.model_fields["orchestrator_timeout_seconds"].default
        )


class TestAC7Auth:
    async def test_no_token_is_a_401(self, client: Any, served: FakeUpstream) -> None:
        """The suite runs with auth disabled by default; the REAL validator is switched
        on the way ``tests/_evidence_rig.identity`` does, with no token presented."""
        with patch("audittrace.auth.get_settings") as settings:
            settings.return_value = MagicMock(auth_enabled=True, auth_required=True)
            response = client.post("/v1/images/generations", json=good_request())
        assert response.status_code == 401
        assert served.requests == [] and await all_rows() == []

    async def test_a_token_without_the_query_scope_is_a_403(
        self, client: Any, served: FakeUpstream
    ) -> None:
        response = post_images(client, good_request(), scope="audittrace:audit")
        assert response.status_code == 403
        assert served.requests == [] and await all_rows() == []

    async def test_the_owner_reads_the_hash_back_and_another_user_gets_a_404(
        self, client: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(image_body(JPEG))
        assert post_images(client, good_request()).status_code == 200
        row = await one_row()
        from tests._evidence_rig import get

        owner = get(
            client, f"/evidence/interactions/{row.id}", USER, "audittrace:audit"
        )
        assert owner.status_code == 200
        shown = owner.json()["interaction"]
        assert shown["output_media"]["images"][0]["sha256"] == sha256(JPEG)
        assert shown["event_class"] == "image_gen"
        assert owner.json()["integrity"]["recomputed"] == "match"
        other = get(
            client, f"/evidence/interactions/{row.id}", OTHER, "audittrace:audit"
        )
        assert other.status_code == 404


class TestO8TheAuditListServesOutputMedia:
    async def test_an_image_row_read_through_get_interactions_carries_the_hash(
        self, client: Any, served: FakeUpstream
    ) -> None:
        served.respond = lambda _i: ok(image_body(JPEG))
        post_images(client, good_request())
        from tests._evidence_rig import get

        listing = get(
            client, "/interactions?event_class=image_gen", USER, "audittrace:audit"
        )
        assert listing.status_code == 200
        rows = listing.json()["interactions"]
        assert len(rows) == 1
        assert rows[0]["output_media"]["images"][0]["sha256"] == sha256(JPEG)
        assert rows[0]["output_media"]["upstream_host"] == served.host


class TestS7TheSharedDecoder:
    def test_the_digest_decodes_with_the_chat_routes_decoder(self) -> None:
        """S7 / M6: one strict base64 decoder for every image the audit names; a second,
        lenient one would hash different bytes than the one the chat path reads."""
        from audittrace.media import digest as media_digest
        from audittrace.services.images import response_digest

        assert response_digest._decode is media_digest._decode
        assert response_digest._decode("!!not-base64!!") == b""


class TestAC10OpenAICompatibility:
    async def test_the_success_response_is_the_openai_shape(
        self, client: Any, served: FakeUpstream
    ) -> None:
        body = post_images(client, good_request()).json()
        assert set(body) == {"created", "data"}
        assert set(body["data"][0]) == {"b64_json", "revised_prompt"}

    async def test_the_error_envelope_has_the_four_openai_keys(
        self, client: Any, served: FakeUpstream
    ) -> None:
        error = error_of(post_images(client, good_request(n=9)))
        assert {"message", "type", "param", "code"} <= set(error)
        assert set(error) - {"message", "type", "param", "code"} == {"status"}


def _unused(_: Callable[..., Any]) -> None:  # pragma: no cover - keeps imports honest
    return None
