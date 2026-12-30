"""IR-1 ADDENDUM-6: the BFF's policy refresh cannot be stopped, cannot lift a limit, keeps its
TLS trust, and tells the console its three numbers.

* B2: the refresh has a client of its own (never an upstream place of user traffic) and no
  exception ends its loop; every failure is logged with its stack.
* S2: only a ``valid`` outcome can raise a number; under any other outcome each field is the
  lower of what is in force and what was answered.
* S6: every transport the lifespan builds gets ``verify`` from the CA-bundle setting.
* B4: ``GET /console/images/limits`` answers the three fields the console enforces.

No test waits on the clock: the refresh period is a fraction of a millisecond, every wait is
turns of the loop until a counted event, and ``wait_for`` is a hang guard, never an assertion.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI

import bff.app as app_module
from bff import (
    console_image_limits,
    image_uploads,
    request_limits,
    request_limits_refresh,
)
from bff.app import create_app, get_http_client, lifespan
from bff.auth import InboundTokenFailure
from bff.config import Settings, get_settings
from bff.upstream_busy_error import UpstreamBusyError
from bff.upstream_gate import GatedTransport

pytestmark = pytest.mark.limit_fetch

BASE = "http://memory-server.test"
EFFECTIVE = f"GET {BASE}/system/request-limits/effective"
NOT_VALID = [
    "missing",
    "unreadable",
    "invalid_json",
    "invalid_schema",
    "too_large",
    "stale",
]


def _settings(**changed: Any) -> Settings:
    return Settings(
        exchange_client_secret="s3cr3t",
        orchestrator_base_url=BASE,
        request_limits_refresh_seconds=0.0001,
        **changed,
    )  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _fresh_limits() -> Iterator[None]:
    get_settings.cache_clear()
    request_limits.reset_for_tests()
    image_uploads.reset_for_tests()
    yield
    get_settings.cache_clear()
    request_limits.reset_for_tests()
    image_uploads.reset_for_tests()


def _document(
    outcome: str = "valid", sha: str | None = "a" * 64, **changed: int
) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "sha256": sha,
        "limits": {**dataclasses.asdict(request_limits.DEFAULTS), **changed},
    }


class MemoryServer(httpx.AsyncBaseTransport):
    """Answers the effective route from a script; counts every fetch it was asked for."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.asked: list[str] = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(f"{request.method} {request.url}")
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, BaseException):
            raise step
        return httpx.Response(200, json=step)

    async def aclose(self) -> None:
        self.closed = True


async def _until(condition: Any) -> None:
    while not condition():
        await asyncio.sleep(0.0001)


def _run(scenario: Any) -> Any:
    return asyncio.run(asyncio.wait_for(scenario, 10))


def _fetch(*answers: Any) -> None:
    async def run() -> None:
        async with httpx.AsyncClient(transport=MemoryServer(*answers)) as client:
            for _ in answers:
                await request_limits_refresh.refresh_once(client, _settings())

    asyncio.run(run())


# --- B2: nothing ends the refresh ---------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [UpstreamBusyError(), RuntimeError("boom"), OSError("net"), AssertionError("bug")],
    ids=lambda e: type(e).__name__,
)
def test_no_exception_ends_the_refresh(
    error: BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if one failure of any kind stops the fetches until the BFF restarts."""
    server = MemoryServer(error, error, _document(json_max_body_bytes=4002))

    async def scenario() -> None:
        async with request_limits_refresh.refreshing(_settings(), transport=server):
            await _until(lambda: request_limits.current().json_max_body_bytes == 4002)
            before = len(server.asked)
            await _until(lambda: len(server.asked) >= before + 3)

    with caplog.at_level(logging.INFO):
        request_limits_refresh._FIRST_RETRY_SECONDS, kept = (
            0.0001,
            request_limits_refresh._FIRST_RETRY_SECONDS,
        )
        try:
            _run(scenario())
        finally:
            request_limits_refresh._FIRST_RETRY_SECONDS = kept
    errors = [
        r for r in caplog.records if r.getMessage() == "request_limits.refresh_error"
    ]
    assert len(errors) == 2
    assert all(
        r.exc_info and r.exc_info[1] is error and r.levelno == logging.ERROR
        for r in errors
    ), "each with its stack"
    assert request_limits.sha256() == "a" * 64


def test_the_refresh_does_not_wait_for_an_upstream_place_of_user_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if the refresh goes through the gate of the user client: with every place taken
    (and nobody leaving) the real lifespan must still fetch, and adopt a CHANGED policy."""
    servers: list[MemoryServer] = []

    def transport(**_kwargs: Any) -> MemoryServer:
        servers.append(MemoryServer(_document(json_max_body_bytes=4002)))
        return servers[-1]

    monkeypatch.setattr(app_module.httpx, "AsyncHTTPTransport", transport)
    monkeypatch.setattr(app_module, "get_settings", lambda: _settings())

    async def scenario() -> tuple[int, int]:
        async with lifespan(FastAPI()):
            gated = get_http_client()._transport
            assert isinstance(gated, GatedTransport)
            gate = gated.gate
            limit = request_limits.current().upstream_max_connections
            gate.in_use = limit  # every upstream place is taken and none comes back
            with pytest.raises(UpstreamBusyError):
                monkeypatch.setattr(
                    request_limits,
                    "_current",
                    dataclasses.replace(
                        request_limits.current(), upstream_acquire_timeout_seconds=0
                    ),
                )
                await get_http_client().get(BASE + "/v1/models")
            refresher = next(s for s in servers if s.asked)
            before = len(refresher.asked)
            refresher.script[:] = [_document(json_max_body_bytes=4003, sha="b" * 64)]
            await _until(lambda: request_limits.current().json_max_body_bytes == 4003)
            return len(refresher.asked) - before, gate.in_use - limit

    fetched_while_full, places_moved = _run(scenario())
    assert fetched_while_full >= 1 and places_moved == 0
    assert request_limits.sha256() == "b" * 64


def test_a_failed_fetch_is_logged_with_its_stack(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Breaks if the reason of a failed fetch is reduced to a class name."""
    with caplog.at_level(logging.INFO):
        _fetch(httpx.ConnectError("refused"))
    (record,) = [
        r
        for r in caplog.records
        if r.getMessage().startswith("request_limits.fetch_failed")
    ]
    assert record.exc_info and isinstance(record.exc_info[1], httpx.ConnectError)


def test_a_failure_is_retried_sooner_than_the_period_and_never_slower() -> None:
    """Breaks if a failure waits a whole period, or if the backoff outgrows the period."""
    delays = [request_limits_refresh.retry_delay(n, 30.0) for n in range(8)]
    assert delays == [30.0, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert [request_limits_refresh.retry_delay(n, 0.5) for n in (0, 1, 5, 500)] == [
        0.5,
        0.5,
        0.5,
        0.5,
    ]


def test_the_refresh_ends_with_its_block_and_closes_its_client() -> None:
    """Breaks if the task or its client outlives the lifespan."""
    server = MemoryServer(_document())

    async def scenario() -> tuple[int, int, int, int]:
        async with request_limits_refresh.refreshing(_settings(), transport=server):
            await _until(lambda: len(server.asked) >= 2)
            running = len(asyncio.all_tasks())
        after = len(server.asked)
        for _ in range(50):
            await asyncio.sleep(0)
        return after, len(server.asked), running, len(asyncio.all_tasks())

    after, later, tasks_inside, tasks_after = _run(scenario())
    assert (tasks_inside, tasks_after) == (2, 1), "the refresh task ends with its block"
    assert later == after and server.closed is True
    assert set(server.asked) == {EFFECTIVE}


# --- S2: a policy that is not valid never lifts a limit -------------------------------------------


@pytest.mark.parametrize("outcome", NOT_VALID)
def test_a_policy_that_is_not_valid_never_lifts_a_limit(
    outcome: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if the defaults the memory server answers during a store outage (longer than its
    serve-stale window) replace a policy that was STRICTER: 1 body per user must not become 8."""
    strict = _document(max_bodies_in_flight_per_user=1, json_max_body_bytes=30_000_000)
    with caplog.at_level(logging.INFO):
        _fetch(strict, _document(outcome, None))
    in_force = request_limits.current()
    assert in_force.max_bodies_in_flight_per_user == 1, (
        "the stricter of last good and default"
    )
    assert (
        in_force.json_max_body_bytes == request_limits.DEFAULTS.json_max_body_bytes
    ), "a RAISED field falls back to its default"
    assert request_limits.sha256() == "a" * 64
    assert [
        r.getMessage() for r in caplog.records if "policy_not_valid" in r.getMessage()
    ] == [f"request_limits.policy_not_valid outcome={outcome} kept_sha256=" + "a" * 64]


@pytest.mark.parametrize("outcome", NOT_VALID)
def test_a_valid_policy_applies_again_as_given_after_the_outage(outcome: str) -> None:
    """Breaks if the stricter-of rule sticks once the policy is readable again."""
    _fetch(
        _document(max_bodies_in_flight_per_user=1),
        _document(outcome, None),
        _document(
            sha="c" * 64,
            max_bodies_in_flight_per_user=5,
            json_max_body_bytes=30_000_000,
        ),
    )
    assert request_limits.current().max_bodies_in_flight_per_user == 5
    assert request_limits.current().json_max_body_bytes == 30_000_000
    assert request_limits.sha256() == "c" * 64


@pytest.mark.parametrize("outcome", NOT_VALID)
def test_control_with_no_policy_ever_adopted_the_defaults_apply(
    outcome: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        _fetch(_document(outcome, None))
    assert (
        request_limits.current() == request_limits.DEFAULTS
        and request_limits.sha256() is None
    )
    assert not [r for r in caplog.records if "policy_not_valid" in r.getMessage()], (
        "no warning while nothing was ever stored"
    )


def test_the_stricter_of_two_sets_of_limits_is_the_lower_number_of_every_field() -> (
    None
):
    low = dataclasses.replace(
        request_limits.DEFAULTS, **{name: 1 for name in request_limits.FIELDS[::2]}
    )
    high = dataclasses.replace(
        request_limits.DEFAULTS, **{name: 2**40 for name in request_limits.FIELDS[1::2]}
    )
    strict = request_limits.strictest(low, high)
    for index, name in enumerate(request_limits.FIELDS):
        assert getattr(strict, name) == (
            1 if index % 2 == 0 else getattr(request_limits.DEFAULTS, name)
        ), name


# --- S6: TLS trust (the two tests of TestLifespanTlsTrust, intent kept, on the transports) --------


def _pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "a6-test-ca")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))  # fmt: skip
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class TestLifespanTlsTrust:
    """The M3-WU-3 CA-mount guard, on what now carries the trust: EVERY upstream transport the
    lifespan builds (user traffic and the policy refresh) gets ``verify`` from
    ``Settings.ca_bundle_path``: the mounted local-CA PEM when set, else httpx's default trust.
    Hardcode ``verify=True`` on either transport and the second test goes RED."""

    def _verify_of_every_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> list[object]:
        seen: list[object] = []

        class _Capturing(httpx.AsyncHTTPTransport):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                seen.append(kwargs.get("verify", "NOT PASSED"))
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(app_module.httpx, "AsyncHTTPTransport", _Capturing)

        async def drive() -> None:
            async with lifespan(FastAPI()):
                pass

        asyncio.run(drive())
        return seen

    def test_empty_ca_bundle_path_verifies_with_default_trust(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AUDITTRACE_BFF_EXCHANGE_CLIENT_SECRET", "s3cr3t")
        monkeypatch.delenv("AUDITTRACE_BFF_CA_BUNDLE_PATH", raising=False)
        get_settings.cache_clear()
        assert self._verify_of_every_transport(monkeypatch) == [True, True]

    def test_set_ca_bundle_path_is_passed_as_verify(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        ca_file = tmp_path / "ca.crt"
        ca_file.write_text(_pem())
        monkeypatch.setenv("AUDITTRACE_BFF_EXCHANGE_CLIENT_SECRET", "s3cr3t")
        monkeypatch.setenv("AUDITTRACE_BFF_CA_BUNDLE_PATH", str(ca_file))
        get_settings.cache_clear()
        assert self._verify_of_every_transport(monkeypatch) == [
            str(ca_file),
            str(ca_file),
        ]

    def test_the_user_client_has_no_trust_of_its_own(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Breaks if a client is built WITHOUT a transport (so with httpx's own default trust)."""
        built: list[dict[str, Any]] = []

        class _Client(httpx.AsyncClient):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                built.append(kwargs)
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(app_module.httpx, "AsyncClient", _Client)

        async def drive() -> None:
            async with lifespan(FastAPI()):
                pass

        asyncio.run(drive())
        assert len(built) == 2 and all(
            isinstance(k.get("transport"), httpx.AsyncBaseTransport)
            and "verify" not in k
            for k in built
        )


# --- B4: what the console is told -------------------------------------------------------------------


@pytest.fixture
def console(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[httpx.AsyncClient, list[str]]]:
    upstream_calls: list[str] = []

    async def claims(token: str | None, *_a: object, **_k: object) -> dict[str, str]:
        if token != "good":
            failure = (
                InboundTokenFailure.MISSING
                if token is None
                else InboundTokenFailure.INVALID
            )
            raise app_module.InboundTokenError("no", failure)
        return {"sub": "alice"}

    def upstream(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(str(request.url))
        return httpx.Response(500)

    monkeypatch.setattr(app_module, "validate_inbound_token", claims)
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: _settings()
    upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    app.dependency_overrides[get_http_client] = lambda: upstream_client
    yield (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bff.test"
        ),
        upstream_calls,
    )


def _get(client: httpx.AsyncClient, token: str | None) -> httpx.Response:
    headers = {"authorization": f"Bearer {token}"} if token else {}
    return asyncio.run(client.get("/console/images/limits", headers=headers))


def test_the_console_is_told_exactly_its_three_fields(
    console: tuple[httpx.AsyncClient, list[str]],
) -> None:
    """Breaks if a field is added to or dropped from what the console learns."""
    client, upstream_calls = console
    response = _get(client, "good")
    assert response.status_code == 200
    assert response.json() == {
        "sha256": None,
        "limits": {
            "image_request_max_bytes": 51_048_576,
            "console_discard_timeout_seconds": 30,
            "console_discard_max_bytes": 204_194_304,
        },
    }
    assert upstream_calls == [], "answered from the limits in force: no upstream call"


@pytest.mark.parametrize("field", console_image_limits.FIELDS)
def test_a_policy_change_moves_the_number_the_console_is_told(
    field: str, console: tuple[httpx.AsyncClient, list[str]]
) -> None:
    """Breaks if the route answers a literal: RAISE one field in the policy and it must move."""
    client, _ = console
    raised = getattr(request_limits.DEFAULTS, field) + 7
    request_limits.adopt(
        dataclasses.replace(request_limits.DEFAULTS, **{field: raised}), "d" * 64
    )
    body = _get(client, "good").json()
    assert body["sha256"] == "d" * 64 and body["limits"][field] == raised
    assert {k: v for k, v in body["limits"].items() if k != field} == {
        k: getattr(request_limits.DEFAULTS, k)
        for k in console_image_limits.FIELDS
        if k != field
    }


@pytest.mark.parametrize("token", [None, "bad"])
def test_a_caller_without_a_valid_token_learns_nothing(
    token: str | None, console: tuple[httpx.AsyncClient, list[str]]
) -> None:
    client, _ = console
    response = _get(client, token)
    assert response.status_code == 401
    assert "limits" not in response.text and "51048576" not in response.text


def test_the_console_fields_are_policy_fields() -> None:
    assert set(console_image_limits.FIELDS) <= set(request_limits.FIELDS)


# --- gate A2: a field below 1 is not a limit ----------------------------------------------------


@pytest.mark.parametrize("field", request_limits.FIELDS)
@pytest.mark.parametrize("value", [0, -1])
def test_an_answer_with_a_field_below_one_changes_nothing(
    field: str, value: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Breaks if a zero from the memory server is adopted: zero places or zero bytes refuses
    every request, and no schema of the BFF's own would have stopped it."""
    with pytest.raises(request_limits.RequestLimitsError):
        request_limits.parse(
            {**dataclasses.asdict(request_limits.DEFAULTS), field: value}
        )
    good = _document(max_bodies_in_flight_per_user=3)
    with caplog.at_level(logging.WARNING):
        _fetch(good, _document(sha="b" * 64, **{field: value}))
    assert (
        request_limits.current().max_bodies_in_flight_per_user,
        request_limits.sha256(),
    ) == (3, "a" * 64)
    assert getattr(request_limits.current(), field) >= 1
    assert (
        sum("request_limits.fetch_failed" in r.getMessage() for r in caplog.records)
        == 1
    )


def test_control_a_field_of_one_is_adopted() -> None:
    _fetch(_document(max_bodies_in_flight_per_user=1))
    assert request_limits.current().max_bodies_in_flight_per_user == 1
