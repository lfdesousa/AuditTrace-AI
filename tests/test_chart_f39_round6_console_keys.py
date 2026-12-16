"""F39 round 6, D7: the console Redis ACL must cover every key the fork really sends.

Laptop run 3 (head 37c01a9b) exited the console LibreChat with ``NOPERM No
permissions to access a key``; the Redis ACL log named
``tools:global:write-fence:{lc::TOOL_CACHE:tools:global}``. The fork has two Redis
clients: ioredis applies the ``lc::`` keyPrefix, the node-redis (``@keyv/redis``)
client does not. ``mcp/catalog/store.ts`` builds two fence key families itself and
sends them raw through the node-redis client, so they never start with ``lc::``.

The expectation comes from ``tests/fixtures/f39_console_redis_surface.json`` (key
templates with fork source lines). Every measured sample key must match at least one
console key pattern under Redis glob rules, and the foreign samples must match none.
Falsifiability: each added key pattern was dropped from both overlays once; the
results are in the build record. Mocks: none, ``helm template`` renders the overlays.
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any

import pytest

from tests.test_chart_f39_round5_console_acl import (
    FIXTURE,
    OVERLAY_A,
    OVERLAY_C,
    OVERLAYS,
    _console_tokens,
)

#: The live ACL LOG object of run 3 (reason=key, user console).
LIVE_DENIED = "tools:global:write-fence:{lc::TOOL_CACHE:tools:global}"


def _surface() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())
    return data


def _redis_glob(pattern: str, key: str) -> bool:
    """Redis glob match for the patterns used here (``*`` only, no ``[`` or ``\\``).

    ``fnmatch`` treats ``{`` and ``}`` literally, as Redis does; the guard below keeps
    the patterns inside the subset where both engines agree.
    """
    assert not any(c in pattern for c in "[]\\?"), pattern
    return fnmatch.fnmatchcase(key, pattern)


def _key_patterns(overlay: Path) -> list[str]:
    return [t[1:] for t in _console_tokens(overlay) if t[0] == "~"]


def _all_samples() -> list[str]:
    s = _surface()
    return [
        *(u["sample"] for u in s["unprefixed_keys"]),
        *(p["sample"] for p in s["prefixed_samples"]),
        s["limiter_keys"]["live_denied"],
        *(f"{f['prefix']}:10.42.0.193" for f in s["limiter_keys"]["families"]),
    ]


def test_fixture_holds_the_live_object_and_sources() -> None:
    s = _surface()
    assert LIVE_DENIED in [u["sample"] for u in s["unprefixed_keys"]]
    assert len(s["unprefixed_keys"]) == 2
    assert len(s["prefixed_samples"]) >= 3 and len(s["foreign_samples"]) >= 3
    for item in (*s["unprefixed_keys"], *s["prefixed_samples"]):
        assert item["source"], item


@OVERLAYS
def test_live_denied_key_is_covered(overlay: Path) -> None:
    assert any(_redis_glob(p, LIVE_DENIED) for p in _key_patterns(overlay))


@OVERLAYS
def test_every_measured_key_template_is_covered(overlay: Path) -> None:
    patterns = _key_patterns(overlay)
    samples = _all_samples()
    assert len(samples) >= 6
    uncovered = [k for k in samples if not any(_redis_glob(p, k) for p in patterns)]
    assert uncovered == []


@OVERLAYS
def test_every_pattern_is_needed_and_foreign_keys_stay_denied(overlay: Path) -> None:
    patterns = _key_patterns(overlay)
    samples = _all_samples()
    for pat in patterns:
        assert any(_redis_glob(pat, k) for k in samples), f"unused pattern {pat}"
    for foreign in _surface()["foreign_samples"]:
        assert not any(_redis_glob(p, foreign) for p in patterns), foreign
    assert not any(p in ("*", "tools:*") for p in patterns)


def test_overlays_carry_identical_key_patterns() -> None:
    assert _key_patterns(OVERLAY_A) == _key_patterns(OVERLAY_C)


def test_redis_glob_helper_rejects_unsupported_syntax() -> None:
    with pytest.raises(AssertionError):
        _redis_glob("a[bc]*", "ab")
