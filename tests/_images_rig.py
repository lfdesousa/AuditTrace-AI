"""IMAGES-AUDITED -- shared rig of the image-route tests (not a test module).

* ``FakeUpstream``: a REAL HTTP server on 127.0.0.1 (ephemeral port) that records the raw
  header NAMES, the path and the body of every request and answers what the test says. The
  route's own shared client (the one the app lifespan builds) talks to it over a real
  socket, so the httpx instrumentor sees the same transport it sees in production (a
  ``httpx.MockTransport`` is not wrapped by it: gate r2 section 7).
* ``images_env``: the settings of one test (env + cleared settings cache).
* ``post_images``: the route through the REAL ``validate_jwt`` + ``require_user`` cold path.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from audittrace import config
from tests._evidence_rig import bearer, identity

USER = "00000000-0000-4000-8000-0000000000a1"
OTHER = "00000000-0000-4000-8000-0000000000b2"
QUERY_SCOPE = "audittrace:query"
PATH = "/v1/images/generations"

JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
WEBP = b"RIFF" + (1024).to_bytes(4, "little") + b"WEBP" + bytes(range(256)) * 4
FORMATS = {"image/jpeg": JPEG, "image/png": PNG, "image/webp": WEBP}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def image_body(
    *images: bytes, revised: str = "", usage: dict[str, Any] | None = None
) -> bytes:
    """An OpenAI-shaped 200 body; the bytes returned are what the route must relay."""
    items = [
        {"b64_json": base64.b64encode(raw).decode(), "revised_prompt": revised}
        for raw in images
    ]
    doc: dict[str, Any] = {"created": 1, "data": items}
    if usage is not None:
        doc["usage"] = usage
    return json.dumps(doc).encode()


Answer = tuple[int, dict[str, str], bytes]


def ok(body: bytes) -> Answer:
    return 200, {"content-type": "application/json"}, body


class FakeUpstream:
    """Records what it receives; answers ``respond(request_index)``."""

    def __init__(self, respond: Callable[[int], Answer] | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self.respond: Callable[[int], Answer] = respond or (
            lambda _i: ok(image_body(JPEG))
        )
        self.hold = threading.Event()  # a test that wants a slow upstream waits on it
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 (stdlib hook name)
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    {
                        "path": self.path,
                        "header_names": sorted({k.lower() for k in self.headers}),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                status, headers, out = outer.respond(len(outer.requests) - 1)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                if headers.get("transfer-encoding") == "chunked":
                    # no content-length: the size is only known by reading the stream
                    self.end_headers()
                    for at in range(0, len(out), 64):
                        piece = out[at : at + 64]
                        self.wfile.write(
                            f"{len(piece):x}\r\n".encode() + piece + b"\r\n"
                        )
                    self.wfile.write(b"0\r\n\r\n")
                    return
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> FakeUpstream:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.hold.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def host(self) -> str:
        return self.base_url.split("//", 1)[1].split("/", 1)[0]


@contextmanager
def images_env(monkeypatch: Any, **env: str) -> Iterator[None]:
    """``AUDITTRACE_IMAGES_*`` for one test, with the settings cache cleared both ways."""
    for name, value in env.items():
        monkeypatch.setenv(f"AUDITTRACE_{name.upper()}", value)
    config.get_settings.cache_clear()
    try:
        yield
    finally:
        config.get_settings.cache_clear()


def post_images(
    client: Any,
    body: Any = None,
    *,
    sub: str = USER,
    scope: str = QUERY_SCOPE,
    headers: dict[str, str] | None = None,
    raw: bytes | None = None,
) -> Any:
    with identity(sub, scope):
        merged = {**bearer(sub), **(headers or {})}
        if raw is not None:
            return client.post(
                PATH,
                content=raw,
                headers={"content-type": "application/json", **merged},
            )
        return client.post(PATH, json=body, headers=merged)


def good_request(**over: Any) -> dict[str, Any]:
    return {
        "model": "flux",
        "prompt": "a lighthouse at dusk",
        "n": 1,
        "size": "1024x1024",
        **over,
    }
