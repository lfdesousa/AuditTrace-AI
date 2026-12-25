"""F39 round 10: no console Redis key pattern may reach the memory-server keyspace.

Round 8 granted the console user ``~*_limiter:*``. The leading ``*`` also matches
``audittrace:layer-cache:episodic:private:bob_limiter:list`` (a principal whose JWT
``sub`` ends in ``_limiter``) and ``audittrace:tool-result:x_limiter:y``: part of the
memory-server keyspace, the ADR-062 cross-tenant boundary, was open to the console.
The round 8 guards only tried ``audittrace:x``, which never contains ``_limiter:``.

This module is the security property, stated from the memory-server side:

* the key shapes are built by the memory-server's OWN builders (imported, not typed
  again), plus adversarial instances (a sub ending in ``_limiter``, ids containing
  ``_limiter:``);
* no console key pattern, in either overlay, matches any of them (fnmatch equals
  Redis glob for these patterns, pinned by ``_redis_glob``; the real-Redis proof is
  ``tests/test_chart_f39_round10_console_key_isolation_redis.py``);
* every console key pattern is anchored (no leading ``*``), so a new pattern cannot
  reintroduce the hole by shape alone;
* every pattern the console has is either ``lc::*``, a measured fence family, or one
  limiter family of the fixture, followed by ``:*``.

Falsifiability: restoring ``~*_limiter:*``, adding ``~*`` or dropping one family each
turn these tests red (results in the build record). Mocks: none.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from audittrace.config import Settings
from audittrace.identity import TokenCache
from audittrace.services.layer_cache import (
    KEY_PREFIX as LAYER_CACHE_PREFIX,
)
from audittrace.services.layer_cache import (
    layer_list_cache_key,
    layer_list_cache_key_private,
)
from audittrace.services.web_search.rate_limit import (
    KEY_PREFIX as WEB_SEARCH_RATE_PREFIX,
)
from audittrace.tools.cache import ToolResultCache
from tests.test_chart_f39_round5_console_acl import FIXTURE, OVERLAYS
from tests.test_chart_f39_round6_console_keys import _key_patterns, _redis_glob

SRC = Path(__file__).parent.parent / "src" / "audittrace"
#: Adversarial identifiers: the reviewer's two reproductions and their cousins.
EVIL_IDS = (
    "bob_limiter",
    "x_limiter:y",
    "file_upload_ip_limiter:10.42.0.193",
    "a_limiter:b_limiter:c",
    "login_limiter",
)


def memory_server_keys() -> list[str]:
    """Every key shape the memory-server writes, from its own builders and defaults."""
    tok = TokenCache.KEY_PREFIX
    tool = ToolResultCache.KEY_PREFIX
    fields = Settings.model_fields
    keys = [
        str(fields["async_persist_stream"].default),
        str(fields["async_persist_dlq"].default),
    ]
    for ident in ("a" * 64, *EVIL_IDS):
        keys += [f"{tok}{ident}", f"{tool}{ident}", f"{WEB_SEARCH_RATE_PREFIX}{ident}"]
    for layer in ("episodic", "procedural"):
        keys.append(layer_list_cache_key(layer))
        for user in ("6f1e0c1a-uuid", *EVIL_IDS):
            keys.append(layer_list_cache_key_private(layer, user))
    return keys


def _key_prefix_assignments() -> set[str]:
    """Every ``KEY_PREFIX = "<literal>"`` (module or class level) under src/audittrace.

    # index-gap: BS-010 (class-body fields are not index nodes; module-level ones are
    # but this one scan covers both with one instrument)
    """
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "KEY_PREFIX" for t in node.targets
            ):
                if isinstance(node.value, ast.Constant) and isinstance(
                    node.value.value, str
                ):
                    found.add(node.value.value)
    return found


def test_the_key_shapes_cover_every_memory_server_prefix_in_source() -> None:
    assert _key_prefix_assignments() == {
        LAYER_CACHE_PREFIX,
        TokenCache.KEY_PREFIX,
        ToolResultCache.KEY_PREFIX,
        WEB_SEARCH_RATE_PREFIX,
    }


def test_enumeration_includes_the_reviewers_two_keys_and_all_shapes() -> None:
    keys = memory_server_keys()
    assert "audittrace:layer-cache:episodic:private:bob_limiter:list" in keys
    assert "audittrace:tool-result:x_limiter:y" in keys
    assert "audittrace:persist:stream" in keys and "audittrace:persist:dlq" in keys
    assert any(k.startswith("audittrace:token:") for k in keys)
    assert len(keys) == len(set(keys)) and len(keys) >= 20
    assert all(k.startswith("audittrace:") for k in keys)


@OVERLAYS
def test_no_console_key_pattern_matches_any_memory_server_key(overlay: Path) -> None:
    patterns = _key_patterns(overlay)
    assert patterns, "no console key pattern rendered"
    reached = [
        (p, k) for k in memory_server_keys() for p in patterns if _redis_glob(p, k)
    ]
    assert reached == []


@OVERLAYS
def test_no_console_key_pattern_can_match_anything_under_audittrace(
    overlay: Path,
) -> None:
    """Structural form: arbitrary tails after ``audittrace:`` are all unreachable."""
    patterns = _key_patterns(overlay)
    tails = ("", "x", "x_limiter:y", ":", "layer-cache:a:private:b_limiter:list")
    for tail in tails:
        key = f"audittrace:{tail}"
        assert not any(_redis_glob(p, key) for p in patterns), key


@OVERLAYS
def test_every_console_key_pattern_is_anchored(overlay: Path) -> None:
    for pat in _key_patterns(overlay):
        assert not pat.startswith("*"), pat
        assert pat != "*" and pat.endswith(":*"), pat


@OVERLAYS
def test_console_key_patterns_are_exactly_prefix_fences_and_one_per_family(
    overlay: Path,
) -> None:
    s: dict[str, Any] = json.loads(FIXTURE.read_text())
    families = [f["prefix"] for f in s["limiter_keys"]["families"]]
    assert len(families) == 25 and len(set(families)) == 25
    assert _key_patterns(overlay) == [
        s["key_prefix"]["pattern"],
        *(u["pattern"] for u in s["unprefixed_keys"]),
        *(f"{fam}:*" for fam in families),
    ]


def test_the_glob_helper_agrees_with_the_known_unsafe_pattern() -> None:
    """Control: the old round 8 pattern DOES reach the reviewer's keys, so the checks
    above are able to fail."""
    old = "*_limiter:*"
    assert _redis_glob(old, "audittrace:layer-cache:episodic:private:bob_limiter:list")
    assert _redis_glob(old, "audittrace:tool-result:x_limiter:y")


def test_anchor_guard_would_reject_a_leading_star() -> None:
    assert "*_limiter:*".startswith("*")
    with pytest.raises(AssertionError):
        _redis_glob("*[x]", "k")
