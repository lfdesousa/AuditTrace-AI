"""Tests for src/audittrace/identity.py — ADR-026 §15.

Covers:
  - UserContext frozen dataclass (immutability, construction)
  - hash_token / is_admin_scope / sentinel_user_context helpers
  - TokenCache (Redis-backed via fakeredis): get/put/invalidate/clear/size,
    JSON round-trip preserves all UserContext fields, TTL eviction,
    namespace isolation, malformed payload handling

The Redis-protocol-compatible ``fakeredis`` library is used in place of
a real Redis instance — same TokenCache class is constructed with a
fake client, the same code paths are exercised. Production wires
``redis.Redis`` from settings via ``get_token_cache``.
"""

from __future__ import annotations

import json
import time

import fakeredis
import pytest

from audittrace.identity import (
    CORPUS_WRITE_SCOPE_GLOB,
    SENTINEL_SUBJECT,
    SENTINEL_USERNAME,
    TokenCache,
    UserContext,
    hash_token,
    is_admin_scope,
    is_privileged_scope,
    sentinel_user_context,
)


@pytest.fixture
def fake_redis():
    """Fresh in-process Redis-protocol-compatible client per test."""
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def cache(fake_redis):
    """TokenCache wrapping the fake Redis with a 5-minute default TTL."""
    return TokenCache(fake_redis, default_ttl_seconds=300)


def _user_ctx(**overrides) -> UserContext:
    base = {
        "user_id": "kc-sub-demo-user",
        "username": "demo-user",
        "agent_type": "opencode",
        "scopes": ("memory:read", "memory:admin"),
        "token_id": "jti-1",
        "is_admin": True,
        "extra": {"email": "demo-user@test"},
    }
    base.update(overrides)
    return UserContext(**base)


# ────────────────────────────── UserContext ──────────────────────────────


class TestUserContext:
    def test_construction_minimal(self):
        ctx = UserContext(
            user_id="uuid-1",
            username="demo-user",
            agent_type="opencode",
            scopes=("memory:read",),
        )
        assert ctx.user_id == "uuid-1"
        assert ctx.username == "demo-user"
        assert ctx.agent_type == "opencode"
        assert ctx.scopes == ("memory:read",)
        assert ctx.token_id is None
        assert ctx.is_admin is False
        assert ctx.extra == {}

    def test_construction_with_admin(self):
        ctx = UserContext(
            user_id="uuid-1",
            username="admin",
            agent_type="opencode",
            scopes=("memory:read", "memory:admin"),
            is_admin=True,
            token_id="jti-1",
        )
        assert ctx.is_admin is True
        assert ctx.token_id == "jti-1"

    def test_immutable(self):
        """Frozen dataclass — assigning fields must raise."""
        ctx = UserContext(
            user_id="u", username="demo-user", agent_type="opencode", scopes=()
        )
        with pytest.raises(Exception):  # FrozenInstanceError
            ctx.user_id = "other"  # type: ignore[misc]


# ─────────────────────────── hash_token / helpers ────────────────────────


class TestHashToken:
    def test_deterministic(self):
        assert hash_token("smk_test123") == hash_token("smk_test123")

    def test_differs_for_different_inputs(self):
        assert hash_token("smk_a") != hash_token("smk_b")

    def test_is_sha256_hex(self):
        h = hash_token("eyJhbGciOiJSUzI1NiJ9.payload.sig")
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)

    def test_is_not_the_raw_token(self):
        token = "smk_test"
        assert hash_token(token) != token


class TestIsAdminScope:
    def test_memory_admin_is_admin(self):
        assert is_admin_scope(["memory:admin"]) is True

    def test_admin_namespace_is_admin(self):
        assert is_admin_scope(["admin:tokens:write"]) is True
        assert is_admin_scope(["admin:audit:read"]) is True

    def test_memory_read_is_not_admin(self):
        assert is_admin_scope(["memory:read", "session:read-own"]) is False

    def test_empty_scopes_is_not_admin(self):
        assert is_admin_scope([]) is False


class TestIsPrivilegedScope:
    """#371 — the residual gap: ``memory:corpus:*:write`` must rank as
    privileged (ADR-062 §4), but MUST NOT be folded into ``is_admin_scope``
    (app-layer authz stays untouched by this change).

    Each corpus-write case below is written to be individually falsifiable:
    delete the ``fnmatch`` clause (or shrink ``CORPUS_WRITE_SCOPE_GLOB`` to
    something that no longer matches) and every ``is True`` assertion here
    goes RED, because ``is_privileged_scope`` would fall back to
    ``is_admin_scope`` alone.
    """

    @pytest.mark.parametrize(
        "collection", ["decisions", "skills", "semantic", "some-future-collection"]
    )
    def test_corpus_write_scope_is_privileged(self, collection):
        assert is_privileged_scope([f"memory:corpus:{collection}:write"]) is True

    @pytest.mark.parametrize(
        "collection", ["decisions", "skills", "semantic", "some-future-collection"]
    )
    def test_corpus_read_scope_is_not_privileged(self, collection):
        assert is_privileged_scope([f"memory:corpus:{collection}:read"]) is False

    def test_plain_layer_write_scope_is_not_privileged(self):
        """``memory:episodic:write`` etc. are ordinary per-user writer
        scopes every legitimate client holds (webui, opencode) — folding
        them in here would make the shadow-client guard cry wolf on every
        normal deployment (ADR-062 §4 distinguishes granular corpus scopes
        from the per-user ``memory:<layer>:*`` scopes)."""
        assert is_privileged_scope(["memory:episodic:write"]) is False
        assert is_privileged_scope(["memory:semantic:write"]) is False

    def test_admin_scope_is_also_privileged(self):
        """``is_privileged_scope`` is a superset of ``is_admin_scope``."""
        assert is_privileged_scope(["audittrace:admin"]) is True
        assert is_privileged_scope(["memory:admin"]) is True

    def test_mixed_scopes_any_privileged_wins(self):
        assert (
            is_privileged_scope(["memory:read", "memory:corpus:decisions:write"])
            is True
        )

    def test_empty_scopes_is_not_privileged(self):
        assert is_privileged_scope([]) is False

    def test_read_scopes_alone_are_not_privileged(self):
        assert is_privileged_scope(["memory:read", "session:read-own"]) is False

    def test_corpus_write_does_not_become_admin_scope(self):
        """Kept SEPARATE from ``is_admin_scope`` on purpose (ADR-062 §4:
        corpus write is operator/curator-tier, not app-admin-tier) —
        a corpus-write holder must rank privileged for shadow-client
        ranking WITHOUT gaining ``is_admin_scope`` / the RLS bypass."""
        scopes = ["memory:corpus:decisions:write"]
        assert is_privileged_scope(scopes) is True
        assert is_admin_scope(scopes) is False

    def test_glob_constant_shape(self):
        """Pin the exact literal the shell guard mirrors verbatim — a
        change here without updating ``post-deploy-verify.sh`` is caught by
        ``TestPrivilegedCorpusScopeSingleSourceOfTruth`` in
        ``tests/test_chart_drift_guards.py``."""
        assert CORPUS_WRITE_SCOPE_GLOB == "memory:corpus:*:write"


class TestSentinelUserContext:
    def test_default_is_admin_for_dev(self):
        ctx = sentinel_user_context()
        assert ctx.user_id == SENTINEL_SUBJECT
        assert ctx.username == SENTINEL_USERNAME
        assert ctx.is_admin is True
        assert "memory:admin" in ctx.scopes
        assert ctx.token_id is None

    def test_sentinel_id_is_uuid_format(self):
        parts = SENTINEL_SUBJECT.split("-")
        assert len(parts) == 5
        assert [len(p) for p in parts] == [8, 4, 4, 4, 12]

    def test_custom_agent_type(self):
        ctx = sentinel_user_context(agent_type="continue")
        assert ctx.agent_type == "continue"


# ─────────────────────────────── TokenCache ─────────────────────────────


class TestTokenCacheBasic:
    def test_get_returns_none_for_missing_key(self, cache):
        assert cache.get("does-not-exist") is None

    def test_put_then_get_round_trips(self, cache):
        ctx = _user_ctx()
        cache.put("hash-1", ctx)
        loaded = cache.get("hash-1")
        assert loaded is not None
        assert loaded.user_id == ctx.user_id
        assert loaded.username == ctx.username
        assert loaded.agent_type == ctx.agent_type
        assert loaded.scopes == ctx.scopes  # tuple after deserialization
        assert loaded.token_id == ctx.token_id
        assert loaded.is_admin == ctx.is_admin
        assert loaded.extra == ctx.extra

    def test_invalidate_removes_entry(self, cache):
        cache.put("hash-1", _user_ctx())
        assert cache.get("hash-1") is not None
        cache.invalidate("hash-1")
        assert cache.get("hash-1") is None

    def test_invalidate_unknown_is_noop(self, cache):
        cache.invalidate("never-existed")  # must not raise

    def test_clear_removes_only_sovereign_keys(self, cache, fake_redis):
        """clear() must NOT touch keys outside the audittrace:token: namespace."""
        cache.put("hash-1", _user_ctx())
        cache.put("hash-2", _user_ctx(user_id="other"))
        # Stash an unrelated key
        fake_redis.set("not-our-key", "should-survive")

        cache.clear()

        assert cache.get("hash-1") is None
        assert cache.get("hash-2") is None
        assert fake_redis.get("not-our-key") == "should-survive"

    def test_size_counts_only_sovereign_keys(self, cache, fake_redis):
        cache.put("hash-1", _user_ctx())
        cache.put("hash-2", _user_ctx(user_id="other"))
        fake_redis.set("not-our-key", "x")
        assert cache.size() == 2

    def test_size_empty_cache(self, cache):
        assert cache.size() == 0


class _PagingRedis:
    """Redis stub whose ``SCAN`` returns one page at a time, including an
    empty page mid-scan.

    ``fakeredis`` holds so few keys in these tests that SCAN always
    completes in a single call with ``count=100``, so the multi-page loop in
    ``TokenCache.clear``/``size`` never runs against it. A real Redis with a
    populated keyspace behaves as modelled here: SCAN returns a *partial*
    batch plus a non-zero continuation cursor, and a batch may legitimately
    be empty when the slots visited in that COUNT window hold no matching
    keys. Everything other than ``scan`` delegates to the real fake.
    """

    def __init__(self, inner, pages: list[list[str]]):
        self._inner = inner
        self._pages = pages
        self.delete_calls: list[tuple[str, ...]] = []

    def scan(self, cursor=0, match=None, count=None):
        page = self._pages[cursor]
        # Cursor 0 is the "scan complete" sentinel, so it can only be
        # returned from the final page.
        next_cursor = cursor + 1 if cursor + 1 < len(self._pages) else 0
        return next_cursor, list(page)

    def delete(self, *keys):
        self.delete_calls.append(keys)
        return self._inner.delete(*keys)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class TestTokenCacheScanPaging:
    """The SCAN loops must drain *every* page, not just the first.

    A revocation that only clears page one leaves valid-looking cached
    ``UserContext`` entries behind, so a revoked token keeps authenticating
    until its TTL expires — the exact failure mode SCAN-based clear() exists
    to avoid.
    """

    def test_clear_drains_every_scan_page(self, fake_redis):
        pages = [
            ["audittrace:token:hash-1"],
            [],  # empty mid-scan page — must not terminate the loop
            ["audittrace:token:hash-2", "audittrace:token:hash-3"],
        ]
        paging = _PagingRedis(fake_redis, pages)
        cache = TokenCache(paging, default_ttl_seconds=300)
        for h in ("hash-1", "hash-2", "hash-3"):
            cache.put(h, _user_ctx(user_id=h))
        fake_redis.set("not-our-key", "should-survive")

        cache.clear()

        # Every page's keys are gone, including the two behind the empty page.
        assert cache.get("hash-1") is None
        assert cache.get("hash-2") is None
        assert cache.get("hash-3") is None
        assert fake_redis.get("not-our-key") == "should-survive"
        # The empty page must not have issued DELETE with zero arguments —
        # real Redis rejects that with "wrong number of arguments".
        assert paging.delete_calls == [
            ("audittrace:token:hash-1",),
            ("audittrace:token:hash-2", "audittrace:token:hash-3"),
        ]

    def test_size_counts_across_scan_pages(self, fake_redis):
        """size() must sum every page, else the /metrics gauge under-reports
        cache occupancy by however much SCAN left on later pages."""
        pages = [
            ["audittrace:token:hash-1"],
            [],
            ["audittrace:token:hash-2", "audittrace:token:hash-3"],
        ]
        cache = TokenCache(_PagingRedis(fake_redis, pages), default_ttl_seconds=300)

        assert cache.size() == 3


class TestTokenCacheTTL:
    def test_explicit_ttl_overrides_default(self, cache, fake_redis):
        cache.put("hash-1", _user_ctx(), ttl_seconds=60)
        # Verify Redis TTL via the fake's TTL command
        ttl = fake_redis.ttl("audittrace:token:hash-1")
        assert 0 < ttl <= 60

    def test_default_ttl_used_when_unspecified(self, cache, fake_redis):
        cache.put("hash-1", _user_ctx())
        ttl = fake_redis.ttl("audittrace:token:hash-1")
        assert 250 < ttl <= 300  # default 300, allow drift

    def test_zero_or_negative_ttl_skips_write(self, cache):
        cache.put("hash-1", _user_ctx(), ttl_seconds=0)
        assert cache.get("hash-1") is None
        cache.put("hash-2", _user_ctx(), ttl_seconds=-5)
        assert cache.get("hash-2") is None

    def test_expired_entry_returns_none(self, cache, fake_redis):
        """An entry past its TTL is gone — fakeredis honours expirations."""
        cache.put("hash-1", _user_ctx(), ttl_seconds=1)
        # Force fakeredis time forward
        time.sleep(1.1)
        assert cache.get("hash-1") is None


class TestTokenCacheNamespace:
    def test_keys_are_prefixed(self, cache, fake_redis):
        cache.put("hash-1", _user_ctx())
        # Direct Redis key should be namespaced
        assert fake_redis.exists("audittrace:token:hash-1")
        assert not fake_redis.exists("hash-1")  # bare key not used

    def test_two_caches_share_redis_safely(self, fake_redis):
        """Multiple TokenCache instances on the same Redis must coexist
        as long as they use the same prefix — but writes from one
        must be visible to the other."""
        cache_a = TokenCache(fake_redis, default_ttl_seconds=60)
        cache_b = TokenCache(fake_redis, default_ttl_seconds=60)

        cache_a.put("hash-1", _user_ctx(user_id="from-a"))
        loaded = cache_b.get("hash-1")
        assert loaded is not None
        assert loaded.user_id == "from-a"


class TestTokenCacheMalformed:
    def test_get_returns_none_on_malformed_json(self, cache, fake_redis):
        """A corrupted cache entry must not crash the middleware."""
        fake_redis.setex("audittrace:token:bad-json", 60, "this is not json")
        assert cache.get("bad-json") is None

    def test_get_returns_none_on_missing_required_field(self, cache, fake_redis):
        """Payload missing user_id should be treated as cache miss."""
        fake_redis.setex(
            "audittrace:token:missing-fields",
            60,
            json.dumps({"username": "demo-user"}),
        )
        assert cache.get("missing-fields") is None
