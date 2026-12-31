"""I3 WU-C1: ``/v1/models`` and ``/v1/chat/completions`` with the catalogue in force and off.

Operator ruling OQ-D (2026-12-28): a model that is not offered is answered 404
``model_not_found`` (ADDENDUM-2 wrote 400 ``model_not_supported``).
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from audittrace.services.model_catalogue import catalogue as catalogue_module
from audittrace.services.runtime_config import store
from tests._evidence_rig import all_rows
from tests._model_catalogue_rig import catalogue_on, settings_env
from tests.test_chat_proxy import _FakeAsyncClient, _patch_async_client

UNKNOWN_BODY = {
    "error": {
        "message": (
            "The model 'mystery' is not offered by this service. "
            "GET /v1/models lists the offered models."
        ),
        "type": "invalid_request_error",
        "param": "model",
        "code": "model_not_found",
        "status": 404,
    }
}
UNAVAILABLE_CODE = "model_catalogue_unavailable"
ANSWER = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop",
        }
    ],
}


def _request(model: Any = ..., **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"messages": [{"role": "user", "content": "hello"}], **extra}
    if model is not ...:
        body["model"] = model
    return body


def _rows() -> list[Any]:
    return asyncio.run(all_rows())


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch, app: Any) -> Iterator[TestClient]:
    with catalogue_on(monkeypatch), TestClient(app) as client:
        yield client


@pytest.fixture
def down(monkeypatch: pytest.MonkeyPatch, app: Any) -> Iterator[TestClient]:
    with catalogue_on(monkeypatch, b"{not json"), TestClient(app) as client:
        yield client


def test_models_ids_equal_enabled_catalogue_ids(on: TestClient) -> None:
    fake = _FakeAsyncClient(get_json={"object": "list", "data": [{"id": "upstream"}]})
    with _patch_async_client(fake):
        response = on.get("/v1/models")
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["qwen", "apertus"]  # default first
    assert {m["id"] for m in body["data"]} == {"qwen", "apertus"}
    assert body["data"][0] == {
        "id": "qwen",
        "object": "model",
        "created": 0,
        "owned_by": "audittrace",
        "default": True,
        "context_length": 1000,
    }
    assert body["data"][1] == {
        "id": "apertus",
        "object": "model",
        "created": 0,
        "owned_by": "audittrace",
        "default": False,
        "label": "Apertus (Swiss)",
    }
    assert fake.last_get_url is None
    assert _rows() == []


def test_models_query_param_is_ignored_when_in_force(on: TestClient) -> None:
    response = on.get("/v1/models", params={"model": "mistral-small"})
    assert response.status_code == 200
    assert [m["id"] for m in response.json()["data"]] == ["qwen", "apertus"]


def test_models_unavailable_is_503_and_writes_no_row(down: TestClient) -> None:
    response = down.get("/v1/models")
    assert response.status_code == 503
    error = response.json()["error"]
    assert (error["code"], error["type"], error["status"]) == (
        UNAVAILABLE_CODE,
        "api_error",
        503,
    )
    assert _rows() == []


@pytest.mark.parametrize("mode", ["inject", "tools"])
def test_chat_unknown_model_is_404_one_failed_row_no_upstream(
    monkeypatch: pytest.MonkeyPatch, app: Any, mode: str
) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with (
        catalogue_on(monkeypatch, AUDITTRACE_MEMORY_MODE=mode),
        TestClient(app) as client,
        _patch_async_client(fake),
    ):
        response = client.post("/v1/chat/completions", json=_request("mystery"))
    assert response.status_code == 404
    assert response.json() == UNKNOWN_BODY
    assert fake.post_calls == [] and fake.last_stream_json is None
    (row,) = _rows()
    assert (row.status, row.failure_class, row.error_detail, row.model) == (
        "failed",
        "request_refused",
        "model_not_found",
        "mystery",
    )


def test_chat_disabled_model_is_404(on: TestClient) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with _patch_async_client(fake):
        response = on.post("/v1/chat/completions", json=_request("off-model"))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert fake.post_calls == []
    (row,) = _rows()
    assert (row.status, row.model) == ("failed", "off-model")


@pytest.mark.parametrize("model", ["Qwen", "qwen ", "QWEN"])
def test_the_match_is_exact_and_case_sensitive(on: TestClient, model: str) -> None:
    with _patch_async_client(_FakeAsyncClient(post_json=ANSWER)):
        response = on.post("/v1/chat/completions", json=_request(model))
    assert response.status_code == 404


def test_chat_enabled_model_is_forwarded_unchanged(on: TestClient) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with _patch_async_client(fake):
        response = on.post("/v1/chat/completions", json=_request("apertus"))
    assert response.status_code == 200
    assert fake.last_post_json["model"] == "apertus"


@pytest.mark.parametrize("model", [..., None, ""], ids=["absent", "null", "empty"])
def test_chat_without_model_uses_default_in_payload_and_row(
    on: TestClient, model: Any
) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with _patch_async_client(fake):
        response = on.post("/v1/chat/completions", json=_request(model))
    assert response.status_code == 200
    assert fake.last_post_json["model"] == "qwen"
    (row,) = _rows()
    assert (row.status, row.model) == ("success", "qwen")


def test_unavailable_is_503_one_failed_row_no_upstream(down: TestClient) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with _patch_async_client(fake):
        response = down.post("/v1/chat/completions", json=_request("qwen"))
    assert response.status_code == 503
    error = response.json()["error"]
    assert (error["code"], error["type"], error["status"]) == (
        UNAVAILABLE_CODE,
        "api_error",
        503,
    )
    assert fake.post_calls == []
    (row,) = _rows()
    assert (row.status, row.failure_class, row.error_detail, row.model) == (
        "failed",
        UNAVAILABLE_CODE,
        UNAVAILABLE_CODE,
        "qwen",
    )


def test_stream_request_refused_as_json_404(on: TestClient) -> None:
    fake = _FakeAsyncClient(stream_lines=[])
    with _patch_async_client(fake):
        response = on.post(
            "/v1/chat/completions", json=_request("mystery", stream=True)
        )
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == UNKNOWN_BODY
    assert fake.last_stream_json is None


def test_media_refusal_wins_over_model_refusal(on: TestClient) -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": "https://example.invalid/a.png"},
                }
            ],
        }
    ]
    response = on.post(
        "/v1/chat/completions", json={"model": "mystery", "messages": messages}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "image_url_not_supported"
    (row,) = _rows()
    assert row.error_detail.startswith("image_url_not_supported")


@pytest.mark.parametrize(
    ("model", "shown"),
    [
        (["qwen"], '["qwen"]'),
        (7, "7"),
        (False, "false"),
        ({"a": "b" * 300}, '{"a": "' + "b" * 193),
        ("z" * 300, "z" * 200),
        ("a\x00b\ud800", "a\ufffdb\ufffd"),
    ],
    ids=["list", "int", "bool", "long-dict", "long-str", "nul-and-surrogate"],
)
def test_non_string_model_row_and_message_cut(
    on: TestClient, model: Any, shown: str
) -> None:
    # ``json.dumps`` writes NUL and a lone surrogate as ``\\u`` escapes: the bytes are
    # valid JSON, and the server decodes them back to the characters themselves.
    response = on.post(
        "/v1/chat/completions",
        content=json.dumps(_request(model)).encode(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 404
    message = response.json()["error"]["message"]
    assert message == (
        f"The model '{shown}' is not offered by this service. "
        "GET /v1/models lists the offered models."
    )
    (row,) = _rows()
    assert row.model == shown and len(row.model) <= 200


# ──────────────────────────── switched off ──────────────────────────────


@pytest.mark.parametrize(
    "model", ["qwen3.5", "no-such-model", ...], ids=["known", "unknown", "absent"]
)
def test_off_forwarded_body_and_row_equal_today(client: Any, model: Any) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with _patch_async_client(fake):
        response = client.post("/v1/chat/completions", json=_request(model))
    assert response.status_code == 200
    sent = fake.last_post_json
    assert ("model" in sent) == (model is not ...)
    if model is not ...:
        assert sent["model"] == model
    (row,) = _rows()
    assert (row.status, row.model) == ("success", "" if model is ... else model)


def test_off_models_body_equals_upstream(client: Any) -> None:
    upstream = {"object": "list", "data": [{"id": "up", "object": "model", "x": 1}]}
    with _patch_async_client(_FakeAsyncClient(get_json=upstream)):
        response = client.get("/v1/models")
    assert response.status_code == 200
    assert response.json() == upstream


def test_off_store_seam_never_called(monkeypatch: pytest.MonkeyPatch, app: Any) -> None:
    calls: list[str] = []

    def touched(key: str, *_args: Any) -> Any:
        calls.append(key)  # the reader catches the raise, so the list is the proof
        raise AssertionError("the catalogue store was asked while switched off")

    monkeypatch.setattr(store, "stat_object", touched)
    monkeypatch.setattr(store, "read_object", touched)
    catalogue_module.CATALOGUE.reset()
    with (
        settings_env(monkeypatch, AUDITTRACE_MODEL_CATALOGUE_ENABLED="false"),
        TestClient(app) as client,
        _patch_async_client(_FakeAsyncClient(post_json=ANSWER, get_json={"data": []})),
    ):
        assert client.get("/v1/models").status_code == 200
        assert (
            client.post("/v1/chat/completions", json=_request("x")).status_code == 200
        )
        assert catalogue_module.CATALOGUE.held is None
    assert calls == []


def test_the_lifespan_refreshes_without_any_request_when_switched_on(
    monkeypatch: pytest.MonkeyPatch, app: Any
) -> None:
    ticked = threading.Event()

    async def one_tick(_seconds: float) -> None:
        ticked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(catalogue_module, "sleep", one_tick)
    with catalogue_on(monkeypatch) as fake, TestClient(app):
        assert ticked.wait(30), "no refresh ran at startup"
        assert fake.stats == 1
        assert catalogue_module.CATALOGUE.held is not None


# ──────────────────────────── the two settings ──────────────────────────


@pytest.mark.parametrize(
    "seed",
    [
        '["a", "a"]',
        '[""]',
        '[" a"]',
        '["a\\nb"]',
        "[" + ", ".join(f'"m{i}"' for i in range(65)) + "]",
    ],
)
def test_a_bad_seed_stops_startup(monkeypatch: pytest.MonkeyPatch, seed: str) -> None:
    from audittrace.config import Settings

    monkeypatch.setenv("AUDITTRACE_MODEL_CATALOGUE_SEED", seed)
    with pytest.raises(ValueError, match="model_catalogue_seed"):
        Settings()


def test_the_defaults_are_off_with_an_empty_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from audittrace.config import Settings

    monkeypatch.delenv("AUDITTRACE_MODEL_CATALOGUE_ENABLED", raising=False)
    monkeypatch.delenv("AUDITTRACE_MODEL_CATALOGUE_SEED", raising=False)
    settings = Settings()
    assert (settings.model_catalogue_enabled, settings.model_catalogue_seed) == (
        False,
        [],
    )


# The off state with a document present in the store: it takes no part.


def test_catalogue_off_models_is_upstream_passthrough(
    monkeypatch: pytest.MonkeyPatch, app: Any
) -> None:
    upstream = {"object": "list", "data": [{"id": "off-model"}, {"id": "other"}]}
    with (
        catalogue_on(monkeypatch),
        settings_env(monkeypatch, AUDITTRACE_MODEL_CATALOGUE_ENABLED="false"),
        TestClient(app) as client,
        _patch_async_client(_FakeAsyncClient(get_json=upstream)),
    ):
        response = client.get("/v1/models")
    assert response.status_code == 200
    assert response.json() == upstream


@pytest.mark.parametrize("model", ["off-model", "mystery"])
def test_catalogue_off_chat_forwards_any_model(
    monkeypatch: pytest.MonkeyPatch, app: Any, model: str
) -> None:
    fake = _FakeAsyncClient(post_json=ANSWER)
    with (
        catalogue_on(monkeypatch),
        settings_env(monkeypatch, AUDITTRACE_MODEL_CATALOGUE_ENABLED="false"),
        TestClient(app) as client,
        _patch_async_client(fake),
    ):
        response = client.post("/v1/chat/completions", json=_request(model))
    assert response.status_code == 200
    assert fake.last_post_json["model"] == model
