"""IR-1 step 4 -- the built intake against a REAL S3 store, both provider backends.

A throwaway RustFS container (``tests/_store_ephemeral.py``) stands in for MinIO and S3.
The application's wrapper (quarantine reads denied) is the one the route uses; what the
store holds is read back with a plain client, past that wrapper.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from audittrace_object_storage import ObjectStorageConfig, create_provider
from minio import Minio

from audittrace import config, dependencies
from audittrace.services.quarantine_denying_provider import (
    QuarantineDenyingObjectStorageClient,
)
from tests._image_ingest_rig import png
from tests._image_ingest_rig_a3 import drive, identity
from tests._image_stream_rig import CLOSING, file_part, policy_of, shape
from tests._store_ephemeral import Store, ephemeral_store

MIB = 1024 * 1024
PNG = png()


@pytest.fixture(scope="module")
def store() -> Iterator[Store]:
    with ephemeral_store("audittrace-image-store-test-") as running:
        yield running


@pytest.fixture(autouse=True)
def _settings_reread() -> Iterator[None]:
    yield
    config.get_settings.cache_clear()


def _raw(store: Store) -> Minio:
    return Minio(
        store.endpoint,
        access_key=store.access_key,
        secret_key=store.secret_key,
        secure=False,
    )


def _config(store: Store, backend: str) -> ObjectStorageConfig:
    if backend == "minio":
        return ObjectStorageConfig(
            backend="minio",
            endpoint=store.endpoint,
            access_key=store.access_key,
            secret_key=store.secret_key,
        )
    return ObjectStorageConfig(
        backend="aws",
        region="us-east-1",
        endpoint_url=f"http://{store.endpoint}",
        use_irsa=False,
        access_key_id=store.access_key,
        secret_access_key=store.secret_key,
    )


@pytest.fixture(params=["minio", "aws"])
def wired(
    request: pytest.FixtureRequest, store: Store, monkeypatch: pytest.MonkeyPatch
) -> tuple[Minio, str]:
    """The route writes through the real provider; returns (plain client, bucket)."""
    provider = QuarantineDenyingObjectStorageClient(
        create_provider(_config(store, request.param))
    )
    monkeypatch.setattr(
        dependencies, "_create_object_storage_provider", lambda settings: provider
    )
    bucket = config.get_settings().minio_shared_bucket
    plain = _raw(store)
    if not plain.bucket_exists(bucket):
        plain.make_bucket(bucket)
    for obj in plain.list_objects(bucket, recursive=True):
        plain.remove_object(bucket, str(obj.object_name))
    return plain, bucket


def _objects(plain: Minio, bucket: str) -> dict[str, bytes]:
    found = {}
    for obj in plain.list_objects(bucket, recursive=True):
        with plain.get_object(bucket, str(obj.object_name)) as response:
            found[str(obj.object_name)] = response.read()
    return found


def _incomplete(plain: Minio, bucket: str) -> list[str]:
    listed = plain._list_multipart_uploads(bucket)
    return [upload.object_name for upload in listed.uploads]


def test_control_the_store_lists_an_upload_that_is_open(
    wired: tuple[Minio, str], store: Store
) -> None:
    """The control of every "no upload is left" check below: an open one IS listed."""
    plain, bucket = wired
    provider = create_provider(_config(store, "minio"))
    with provider.staged_put(bucket, "quarantine/control/original") as staged:
        staged.write(b"x" * (6 * MIB))
        assert _incomplete(plain, bucket) == ["quarantine/control/original"]
    assert _incomplete(plain, bucket) == []


def test_files_are_stored_byte_for_byte_and_no_upload_is_left(
    client: Any, monkeypatch: pytest.MonkeyPatch, wired: tuple[Minio, str]
) -> None:
    plain, bucket = wired
    big = PNG + bytes(range(256)) * (11 * MIB // 256)
    with identity([]):
        answer = drive(
            client,
            monkeypatch,
            shape(file_part(big) + file_part(PNG) + CLOSING, piece=65536),
        )
    assert answer.status == 202, answer.body
    items = answer.json()["items"]
    stored = {key.split("/")[2]: data for key, data in _objects(plain, bucket).items()}
    assert stored == {items[0]["image_id"]: big, items[1]["image_id"]: PNG}
    assert all(key.startswith("quarantine/") for key in _objects(plain, bucket))
    assert _incomplete(plain, bucket) == []


@pytest.mark.parametrize(
    ("body", "status", "stored"),
    [
        (file_part(PNG + b"z" * (7 * MIB)) + file_part(PNG) + CLOSING, 202, 1),
        (file_part(PNG + b"z" * (6 * MIB))[:-2], 400, 0),
        (file_part(PNG) + file_part(PNG + b"z" * (6 * MIB)), 400, 0),
    ],
    ids=["over_the_ceiling", "cut_after_a_part", "cut_second_file"],
)
def test_a_refused_file_leaves_neither_object_nor_upload(
    client: Any,
    monkeypatch: pytest.MonkeyPatch,
    wired: tuple[Minio, str],
    body: bytes,
    status: int,
    stored: int,
) -> None:
    plain, bucket = wired
    policy_of(monkeypatch, image_file_max_bytes=6 * MIB + 1024)
    with identity([]):
        answer = drive(client, monkeypatch, shape(body, piece=65536))
    assert answer.status == status, answer.body
    assert len(_objects(plain, bucket)) == stored
    assert _incomplete(plain, bucket) == []
