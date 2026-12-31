"""Shared fixtures for the LibreChat BFF test suite.

Sets ``AUDITTRACE_BFF_ENV=test`` (mirrors the root ``tests/conftest.py``
pattern for ``audittrace.config``) BEFORE anything imports ``bff.config``,
so ``bff.config._ENV_FILE`` never tries to load a developer's local
``.env``. Also provides the RSA test key pair + JWT-signing helper every
BFF test file uses to build inbound/minted tokens — same technique as
``tests/test_auth.py`` (no real Keycloak required).
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace

os.environ["AUDITTRACE_BFF_ENV"] = "test"
os.environ.setdefault("AUDITTRACE_BFF_EXCHANGE_CLIENT_SECRET", "test-secret-never-real")

import pytest  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from jose import jwk, jwt  # noqa: E402

import bff.app as bff_app  # noqa: E402
from bff import auth as bff_auth  # noqa: E402
from bff import image_uploads, refusal_record, request_limits  # noqa: E402
from bff.config import get_settings  # noqa: E402

# ── Test RSA key pair (BFF's own realm; independent of test_auth.py's) ──────

_test_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_test_public_key = _test_private_key.public_key()

TEST_PRIVATE_PEM = _test_private_key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
).decode()

TEST_PUBLIC_PEM = _test_public_key.public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

TEST_ISSUER = "http://keycloak:8080/realms/audittrace"

# The realm's JWKS entry for the test key, as Keycloak publishes one (a JSON
# Web Key with kid, use and alg), and the kid a token signed by it names.
TEST_KID = "test-rs256-1"
TEST_JWK: dict[str, str] = {
    **jwk.construct(TEST_PUBLIC_PEM, "RS256").to_dict(),
    "kid": TEST_KID,
    "use": "sig",
}


def make_token(
    sub: str = "alice",
    issuer: str = TEST_ISSUER,
    exp_offset: int = 3600,
    extra_claims: dict | None = None,
    private_pem: str = TEST_PRIVATE_PEM,
    kid: str | None = TEST_KID,
) -> str:
    """Sign a test JWT. No ``aud`` claim by default — the BFF's inbound-
    token validation deliberately does not enforce one (see
    ``bff/auth.py``); tests that need a specific audience pass it via
    ``extra_claims``."""
    now = int(time.time())
    claims = {
        "iss": issuer,
        "sub": sub,
        "iat": now,
        "exp": now + exp_offset,
    }
    if extra_claims:
        claims.update(extra_claims)
    headers = {"kid": kid} if kid is not None else None
    return jwt.encode(claims, private_pem, algorithm="RS256", headers=headers)


@pytest.fixture(autouse=True)
def _reset_bff_state():
    """Isolate every test from cached Settings, the JWKS cache and the refusal-record
    rate window (a per-user minute bound that survives across modules: a later test that
    asserts a recorded refusal would otherwise depend on how many earlier ones the same
    user already spent)."""
    get_settings.cache_clear()
    bff_auth.reset_jwks_state_for_tests()
    refusal_record.reset_rate_state_for_tests()
    yield
    get_settings.cache_clear()
    bff_auth.reset_jwks_state_for_tests()
    refusal_record.reset_rate_state_for_tests()


def pytest_configure(config: pytest.Config) -> None:
    """The BFF's own mark, registered here: the repo's pytest options are a frozen
    golden (tests/test_ci_make_test_parity.py)."""
    config.addinivalue_line(
        "markers",
        "limit_fetch: a BFF test that drives the real request-limits fetch in the "
        "lifespan (every other BFF test runs on the built-in limits).",
    )


@pytest.fixture(autouse=True)
def _built_in_limits(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Every BFF test starts on the built-in request limits, and the lifespan asks no
    memory server for them (ADDENDUM-5 B5: there is none here, and the failed fetch
    would add a warning to tests that pin exactly one). A test of the fetch itself
    carries ``@pytest.mark.limit_fetch``."""
    request_limits.reset_for_tests()
    image_uploads.reset_for_tests()
    if request.node.get_closest_marker("limit_fetch") is None:

        @contextlib.asynccontextmanager
        async def no_fetch(_settings: object) -> AsyncIterator[None]:
            yield

        monkeypatch.setattr(
            bff_app, "request_limits_refresh", SimpleNamespace(refreshing=no_fetch)
        )
    yield
    request_limits.reset_for_tests()
    image_uploads.reset_for_tests()
