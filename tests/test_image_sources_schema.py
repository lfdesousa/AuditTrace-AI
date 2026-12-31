"""IR-1 ADDENDUM-1 (B1) -- the sources file, to the B6 ``runtime_config`` contract.

Replaces ``tests/test_image_sources_file.py`` and ``tests/test_runtime_config_reader.py`` (both
withdrawn: they assert the contract the B6 gate r2 ruling withdrew). The shared reader itself is
proven by B6's ``TestTheSharedReader``; nothing here re-tests it. Every test imports inside the
test: ``audittrace.services.runtime_config`` (B6) and ``audittrace.services.image_store.sources``
(IR-1) do not exist at the pin, so each id is collected, counted and red.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "audittrace"
SOURCES = "audittrace.services.image_store.sources"
KEY = "policy/image-sources/sources.json"
MAX_BYTES = 65536
NOT_VALID = ("missing", "unreadable", "invalid_json", "invalid_schema", "too_large", "stale")
GOOD: dict[str, Any] = {
    "version": 1,
    "sources": [
        {"name": "pilot-s3", "scheme": "s3", "enabled": True, "params": {"bucket": "memory-shared", "prefix": "images/"}, "credential_ref": "kv/audittrace/object-storage"},
        {"name": "archive-s3", "scheme": "s3", "enabled": True, "params": {"bucket": "archive", "prefix": "img/"}, "credential_ref": "kv/audittrace/archive"},
        {"name": "team-dropbox", "scheme": "dropbox", "enabled": False, "params": {"folder": "/visuals"}, "credential_ref": "kv/audittrace/dropbox"},
    ],
}


def _mod(name: str) -> Any:
    return importlib.import_module(name)


def _schema(*schemes: str) -> Any:
    return _mod(f"{SOURCES}.schema").ImageSourcesSchema(known_schemes=frozenset(schemes))


def _edited(index: int, **over: Any) -> dict[str, Any]:
    doc = {"version": 1, "sources": [dict(s) for s in GOOD["sources"]]}
    doc["sources"][index].update(over)
    return doc


def test_control_the_outcome_vocabulary_is_the_shared_one() -> None:
    assert set(_mod("audittrace.services.runtime_config.outcomes").OUTCOMES) == {"valid", *NOT_VALID}


def test_the_schema_is_a_config_schema_with_the_schemes_as_an_argument() -> None:
    base = _mod("audittrace.services.runtime_config.schema").ConfigSchema
    assert isinstance(_schema("s3"), base)


def test_the_key_and_the_size_bound_are_constants() -> None:
    reader = _mod(f"{SOURCES}.reader")
    assert (reader.IMAGE_SOURCES_KEY, reader.IMAGE_SOURCES_MAX_BYTES) == (KEY, MAX_BYTES)


def test_no_setting_moves_the_key() -> None:
    from audittrace.config import Settings

    assert _mod(f"{SOURCES}.reader").IMAGE_SOURCES_KEY == KEY
    assert [name for name in Settings.model_fields if "image_sources" in name] == []


def test_the_reader_is_built_with_the_contract_arguments_only(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _mod(f"{SOURCES}.reader")
    seen: dict[str, Any] = {}

    def spy(*args: Any, **kwargs: Any) -> object:
        seen.update(args=args, kwargs=kwargs)
        return object()

    monkeypatch.setattr(reader, "RuntimeConfigReader", spy)
    reader.build_sources_reader(known_schemes=frozenset({"s3"}))
    assert seen["args"][0] == KEY and isinstance(seen["args"][1], reader.ImageSourcesSchema)
    assert seen["kwargs"] == {"max_bytes": MAX_BYTES, "refresh_s": 60, "max_stale_s": 300}


def test_a_valid_document_parses_and_two_sources_share_a_scheme() -> None:
    parsed = _schema("s3", "dropbox").parse(GOOD)
    assert [(s.name, s.scheme, s.enabled) for s in parsed] == [("pilot-s3", "s3", True), ("archive-s3", "s3", True), ("team-dropbox", "dropbox", False)]


@pytest.mark.parametrize(
    "document",
    [
        _edited(2, enabled=True),
        _edited(1, name="pilot-s3"),
        _edited(0, name="builtin-s3"),
        _edited(0, secret_key="not-a-real-key"),
        _edited(0, params={"access_key": "x"}),
        _edited(0, credential_ref="https://vault.example/v1/kv"),
        _edited(1, params={"bucket": "memory-shared", "prefix": "images/"}),
        {"version": 2, "sources": []},
        {"version": 1},
        [],
        "text",
    ],
    ids=["enabled_unknown_scheme", "duplicate_name", "reserved_name", "secret_key", "secret_in_params", "credential_url",
         "two_sources_one_location", "version", "no_sources", "not_an_object", "a_string"],
)
def test_a_violation_is_a_schema_error(document: Any) -> None:
    error = _mod("audittrace.services.runtime_config.errors").SchemaError
    assert issubclass(error, ValueError)
    with pytest.raises(error):
        _schema("s3").parse(document)


@pytest.mark.parametrize("outcome", NOT_VALID)
def test_every_outcome_that_is_not_valid_gives_exactly_the_builtin_source(outcome: str) -> None:
    snapshot = _mod("audittrace.services.runtime_config.snapshot").ConfigSnapshot(outcome, None, None, None, False)
    assert [s.name for s in _mod(f"{SOURCES}.effective").effective_sources(snapshot)] == ["builtin-s3"]


def test_a_valid_outcome_adds_the_enabled_sources_after_the_builtin_one() -> None:
    value = _schema("s3", "dropbox").parse(GOOD)
    snapshot = _mod("audittrace.services.runtime_config.snapshot").ConfigSnapshot("valid", value, "a" * 64, "etag-1", False)
    assert [s.name for s in _mod(f"{SOURCES}.effective").effective_sources(snapshot)] == ["builtin-s3", "pilot-s3", "archive-s3"]


def test_the_row_records_what_the_reader_said() -> None:
    snapshot = _mod("audittrace.services.runtime_config.snapshot").ConfigSnapshot("stale", None, None, None, False)
    assert _mod(f"{SOURCES}.effective").row_fields(snapshot, "builtin-s3") == {
        "source_name": "builtin-s3", "sources_outcome": "stale", "sources_sha256": None, "sources_etag": None, "sources_served_from_cache": False}


def test_the_withdrawn_names_are_gone_and_the_reader_has_no_fallback() -> None:
    package = SRC / "services" / "image_store" / "sources"
    modules = sorted(package.rglob("*.py")) if package.is_dir() else []
    assert modules, "image_store/sources has no modules"
    names = {n.id for m in modules for n in ast.walk(ast.parse(m.read_text())) if isinstance(n, ast.Name)}
    names |= {n.arg for m in modules for n in ast.walk(ast.parse(m.read_text())) if isinstance(n, ast.keyword) and n.arg}
    assert names & {"SNAPSHOT_ORIGINS", "RuntimeConfigSnapshot", "image_sources_key", "parse_sources", "fallback", "provider", "bucket"} == set()


def test_there_is_no_write_route_for_the_sources_file(app: Any) -> None:
    assert _mod(f"{SOURCES}.reader").IMAGE_SOURCES_KEY == KEY
    assert [p for p in app.openapi()["paths"] if "image-sources" in p] == []
