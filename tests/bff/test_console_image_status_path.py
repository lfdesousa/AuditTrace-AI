"""IR-1 console upload control: the path the console reads an image row through.

The LibreChat fork reads the state of an uploaded image with ``GET /memory/images/<id>``
through the general memory proxy (fork ``consoleImagesClient.readConsoleImage``). Nothing
in the BFF is new for it; these two tests pin what the fork depends on. Each states what
breaks it.
"""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from bff.app import create_app, get_http_client
from bff.config import get_settings
from bff.console_images_scopes import IMAGE_INGEST_SCOPES
from bff.memory_scopes import MEMORY_SCOPE_STRING
from tests.bff.conftest import TEST_JWK, make_token
from tests.bff.test_console_files import (
    KEYCLOAK_JWKS_URL,
    KEYCLOAK_TOKEN_URL,
    ORCHESTRATOR_BASE,
    _minted_token_for,
    _settings,
)

IMAGE_ID = "fae18535-dc1f-4559-8e61-dbca2e33a613"
ROW = {"image_id": IMAGE_ID, "state": "stored", "refusal_code": None}
AUTH = {"Authorization": f"Bearer {make_token(sub='a')}"}


class _Backend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.scopes: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json={"keys": [TEST_JWK]})
        if url == KEYCLOAK_TOKEN_URL:
            self.scopes += parse_qs(request.read().decode())["scope"]
            return httpx.Response(200, json={"access_token": _minted_token_for("a")})
        if url.startswith(ORCHESTRATOR_BASE):
            self.calls.append((request.method, url))
            return httpx.Response(200, json=ROW)
        raise AssertionError(f"unexpected upstream call: {url}")


@pytest.fixture
def backend() -> _Backend:
    return _Backend()


@pytest.fixture
def client(backend: _Backend) -> Iterator[TestClient]:
    app = create_app()
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(backend.handler))
    app.dependency_overrides[get_settings] = lambda: _settings()
    app.dependency_overrides[get_http_client] = lambda: upstream
    with TestClient(app) as test_client:
        yield test_client


def test_the_console_reads_an_image_row_through_the_memory_proxy(
    client: TestClient, backend: _Backend
) -> None:
    """Breaks if the proxy stops forwarding ``images/<id>`` or asks for the upload scope."""
    answer = client.get(f"/memory/images/{IMAGE_ID}", headers=AUTH)
    assert answer.status_code == 200, answer.text
    assert answer.json() == ROW
    assert backend.calls == [("GET", f"{ORCHESTRATOR_BASE}/memory/images/{IMAGE_ID}")]
    assert backend.scopes == [f"{MEMORY_SCOPE_STRING} openid"]
    assert not set(IMAGE_INGEST_SCOPES) & set(backend.scopes[0].split())


def test_the_bff_has_no_console_route_that_reads_an_image(
    client: TestClient, backend: _Backend
) -> None:
    """Breaks if a read route appears under ``/console/images``: the fork must then be re-pointed on purpose."""
    answer = client.get(f"/console/images/{IMAGE_ID}", headers=AUTH)
    assert answer.status_code == 404
    assert answer.json()["error"]["code"] == "not_found"
    assert backend.calls == [] and backend.scopes == []
