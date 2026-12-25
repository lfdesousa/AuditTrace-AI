"""B6 WEB-SEARCH-AUDITED S1 round 2, F5: the AC-1 "mounted once" instrument must see a
double mount on fastapi 0.162, and the document comparison it replaced must be shown blind.

Falsifiability: ``mount_count`` returning a constant, or counting paths instead of mounts,
makes the double-mount test RED.
"""

from __future__ import annotations

import warnings

from fastapi import APIRouter, FastAPI

from tests._web_search_mount import mount_count


def _app(mounts: int) -> tuple[FastAPI, APIRouter]:
    router = APIRouter()

    @router.post("/web/search")
    def search() -> dict[str, str]:
        return {}

    app = FastAPI()
    for _ in range(mounts):
        app.include_router(router, prefix="/v1")
    return app, router


def _paths(app: FastAPI) -> dict[str, list[str]]:
    with warnings.catch_warnings():
        warnings.simplefilter(
            "ignore"
        )  # fastapi warns about the duplicate operation id
        document = app.openapi()
    return {p: sorted(m) for p, m in document["paths"].items()}


def test_the_mount_count_sees_one_and_two_mounts() -> None:
    once_app, once = _app(1)
    twice_app, twice = _app(2)
    assert mount_count(once_app, once) == 1
    assert mount_count(twice_app, twice) == 2


def test_the_openapi_document_the_old_check_read_is_blind_to_a_double_mount() -> None:
    once_app, _ = _app(1)
    twice_app, _ = _app(2)
    assert _paths(once_app) == _paths(twice_app) == {"/v1/web/search": ["post"]}


def test_the_count_ignores_a_different_router() -> None:
    app, _ = _app(1)
    assert mount_count(app, APIRouter()) == 0
