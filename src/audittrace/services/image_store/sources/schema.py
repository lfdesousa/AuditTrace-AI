"""The strict shape of the sources file."""

from __future__ import annotations

from typing import Any

from audittrace.services.image_store.sources.source import ImageSource
from audittrace.services.runtime_config.errors import SchemaError
from audittrace.services.runtime_config.schema import ConfigSchema

#: Always present and never declarable by the file.
BUILTIN_NAME = "builtin-s3"
_KEYS = frozenset({"name", "scheme", "enabled", "params", "credential_ref"})
_SECRET_WORDS = ("secret", "password", "token", "access_key", "key_id", "credential")


def _fail(reason: str) -> None:
    raise SchemaError(reason)


class ImageSourcesSchema(ConfigSchema[tuple[ImageSource, ...]]):
    """``known_schemes`` are the schemes this build can serve."""

    def __init__(self, *, known_schemes: frozenset[str]) -> None:
        self.known_schemes = known_schemes

    def parse(self, document: Any) -> tuple[ImageSource, ...]:
        if (
            not isinstance(document, dict)
            or set(document) != {"version", "sources"}
            or document["version"] != 1
            or not isinstance(document["sources"], list)
        ):
            _fail("the file is {version: 1, sources: [...]}")
        parsed = tuple(self._source(entry) for entry in document["sources"])
        names = [s.name for s in parsed]
        places = [(s.params.get("bucket"), s.params.get("prefix")) for s in parsed]
        if len(set(names)) != len(names) or BUILTIN_NAME in names:
            _fail("source names are unique and builtin-s3 is reserved")
        located = [p for p in places if p != (None, None)]
        if len(set(located)) != len(located):
            _fail("two sources name one location")
        return parsed

    def _source(self, entry: Any) -> ImageSource:
        if not isinstance(entry, dict) or set(entry) != _KEYS:
            _fail("a source has exactly name, scheme, enabled, params, credential_ref")
        name, scheme, enabled = entry["name"], entry["scheme"], entry["enabled"]
        params, ref = entry["params"], entry["credential_ref"]
        if not (isinstance(name, str) and name and isinstance(scheme, str) and scheme):
            _fail("name and scheme are non-empty strings")
        if not isinstance(enabled, bool):
            _fail("enabled is a boolean")
        if not isinstance(params, dict) or not all(
            isinstance(v, str | int | bool)
            and not any(word in str(k).lower() for word in _SECRET_WORDS)
            for k, v in params.items()
        ):
            _fail("params are flat scalars that name no secret")
        if not isinstance(ref, str) or not ref or "://" in ref:
            _fail("credential_ref is a vault path name")
        if enabled and scheme not in self.known_schemes:
            _fail("an enabled source needs a scheme this build serves")
        return ImageSource(name, scheme, enabled, dict(params), ref)
