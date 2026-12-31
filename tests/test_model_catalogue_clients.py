"""I3 round 5 (review r3 A1): what the bounded store clients verify and sign with.

The bounded providers build their OWN minio and boto3 clients, so certificate checking
and the credential choice of the shared provider do not carry over by themselves. Each
test reads through ``store.bounded`` against a local server and looks at what the server
received; the server also answers the STS web-identity call.
"""

from __future__ import annotations

import contextlib
import datetime
import http.server
import ipaddress
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import pytest
import urllib3
from botocore.exceptions import SSLError as BotoSSLError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from audittrace.services.runtime_config import bounded_client, store
from tests._model_catalogue_rig import settings_env
from tests.test_model_catalogue import WAIT

KEY = "policy/models/catalogue.json"
STATIC_KEY = "AKSTATIC"
TOKEN_KEY = "AKFROMTOKEN"
LOCATION = (
    b'<LocationConstraint xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b"</LocationConstraint>"
)
STS_ANSWER = f"""<AssumeRoleWithWebIdentityResponse
 xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<AssumeRoleWithWebIdentityResult><Credentials>
<AccessKeyId>{TOKEN_KEY}</AccessKeyId><SecretAccessKey>t</SecretAccessKey>
<SessionToken>st</SessionToken><Expiration>2999-01-01T00:00:00Z</Expiration>
</Credentials></AssumeRoleWithWebIdentityResult>
</AssumeRoleWithWebIdentityResponse>""".encode()


class Handler(http.server.BaseHTTPRequestHandler):
    """An object that exists, the bucket location, and STS."""

    server: Recording

    def _answer(self, body: bytes, **headers: str) -> None:
        self.server.seen.append((self.command, self.headers.get("Authorization", "")))
        self.send_response(200)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:
        self._answer(
            b"", ETag='"etag-1"', Last_Modified="Thu, 31 Dec 2026 10:00:00 GMT"
        )

    def do_GET(self) -> None:
        self._answer(LOCATION, Content_Type="application/xml")

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(STS_ANSWER, Content_Type="text/xml")

    def log_message(self, format: str, *args: Any) -> None:
        pass


class Recording(http.server.ThreadingHTTPServer):
    """Keeps the method and ``Authorization`` of every request that reached it."""

    def __init__(self, tls: ssl.SSLContext | None) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.seen: list[tuple[str, str]] = []
        self.scheme = "http" if tls is None else "https"
        if tls is not None:
            self.socket = tls.wrap_socket(self.socket, server_side=True)

    @property
    def url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.server_address[1]}"

    def signers(self) -> set[str]:
        """The access key ids that signed the object HEADs."""
        return {
            auth.partition("Credential=")[2].partition("/")[0]
            for method, auth in self.seen
            if method == "HEAD"
        }


@contextlib.contextmanager
def serving(tls: ssl.SSLContext | None = None) -> Iterator[Recording]:
    with Recording(tls) as server, contextlib.ExitStack() as stack:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, WAIT)
        stack.callback(server.shutdown)
        yield server


def self_signed(directory: Path) -> tuple[Path, ssl.SSLContext]:
    """A certificate for 127.0.0.1 that no trust store holds, and a server context."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    day = datetime.timedelta(days=1)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - day)
        .not_valid_after(now + day)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = directory / "server.pem"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private = directory / "server.key"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pem, private)
    return pem, context


def read_etag() -> str:
    """The object's ETag through the bounded seam (boto3 keeps the quotes)."""
    etag = store.stat_object(KEY)
    assert etag is not None
    return etag.strip('"')


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Nothing of the machine's trust, proxy or AWS setup reaches the clients."""
    for name in (
        "SSL_CERT_FILE",
        "AWS_CA_BUNDLE",
        "REQUESTS_CA_BUNDLE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
        "AWS_ENDPOINT_URL",
        "AWS_ENDPOINT_URL_STS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        monkeypatch.setenv(name, str(tmp_path / "absent"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    # the default session keeps the first credentials it resolved
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    with contextlib.ExitStack() as stack:
        stack.callback(bounded_client.bounded_provider.cache_clear)
        bounded_client.bounded_provider.cache_clear()
        yield


@contextlib.contextmanager
def configured(
    monkeypatch: pytest.MonkeyPatch, backend: str, url: str, *, irsa: bool = False
) -> Iterator[None]:
    """The settings of ``backend`` at ``url``; the static keys are set in every case."""
    if backend == "minio":
        env = {
            "AUDITTRACE_OBJECT_STORAGE_BACKEND": "minio",
            "AUDITTRACE_MINIO_URL": url,
            "AUDITTRACE_MINIO_ACCESS_KEY": STATIC_KEY,
            "AUDITTRACE_MINIO_SECRET_KEY": "s",
        }
    else:
        env = {
            "AUDITTRACE_OBJECT_STORAGE_BACKEND": "aws",
            "AUDITTRACE_AWS_REGION": "eu-central-1",
            "AUDITTRACE_AWS_BUCKET": "shared",
            "AUDITTRACE_AWS_PRIVATE_BUCKET": "private",
            "AUDITTRACE_AWS_ENDPOINT_URL": url,
            "AUDITTRACE_AWS_USE_IRSA": "true" if irsa else "false",
            "AUDITTRACE_AWS_ACCESS_KEY_ID": STATIC_KEY,
            "AUDITTRACE_AWS_SECRET_ACCESS_KEY": "s",
        }
    with settings_env(monkeypatch, **env), store.bounded(WAIT):
        yield


@pytest.mark.parametrize(
    ("backend", "error"),
    [("minio", urllib3.exceptions.SSLError), ("aws", BotoSSLError)],
)
def test_a_bounded_client_refuses_an_untrusted_certificate(
    backend: str,
    error: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, context = self_signed(tmp_path)
    with serving(context) as server:
        with configured(monkeypatch, backend, server.url):
            with pytest.raises(error, match="CERTIFICATE_VERIFY_FAILED"):
                store.stat_object(KEY)
    assert server.seen == []


@pytest.mark.parametrize(
    ("backend", "variable"),
    [("minio", "SSL_CERT_FILE"), ("aws", "AWS_CA_BUNDLE")],
)
def test_a_bounded_client_trusts_the_configured_ca(
    backend: str, variable: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The control of the refusal above: the same server, its CA configured."""
    pem, context = self_signed(tmp_path)
    monkeypatch.setenv(variable, str(pem))
    with serving(context) as server:
        with configured(monkeypatch, backend, server.url):
            assert read_etag() == "etag-1"


@pytest.mark.parametrize("backend", ["minio", "aws"])
def test_a_bounded_client_signs_with_the_configured_static_keys(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving() as server:
        with configured(monkeypatch, backend, server.url):
            assert read_etag() == "etag-1"
    assert server.signers() == {STATIC_KEY}


def test_with_web_identity_the_bounded_client_signs_with_the_token_chain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Static keys left in the settings are not used: the chain asks STS."""
    token = tmp_path / "token"
    token.write_text("web-identity-jwt")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(token))
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::000000000000:role/reader")
    with serving() as server:
        monkeypatch.setenv("AWS_ENDPOINT_URL_STS", server.url)
        with configured(monkeypatch, "aws", server.url, irsa=True):
            assert read_etag() == "etag-1"
    assert server.signers() == {TOKEN_KEY}
    assert "POST" in [method for method, _ in server.seen]
