"""IR-1 ADDENDUM-2 -- the memory-server side: runtime policy, the pilot cap, scopes by tier,
the curator client, the migration contract (gate r2 S1, R4), the /tmp bound (S4), one vocabulary (B2).

Controls (``test_control_...``) are green today by design. Every other test is red today, on an
assertion about today's product or because a module of the work unit does not exist yet (those
import INSIDE the test, so each id is collected and counted). No test waits on a clock.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from audittrace import auth
from audittrace.config import Settings
from audittrace.identity import is_privileged_scope
from audittrace.memory_body_limit_middleware import MemoryBodyLimitMiddleware
from tests._chart_cells import BASE_SET, helm_template, render_cell
from tests._evidence_rig import bearer, identity
from tests._image_ingest_rig import CORPUS_IMAGE_SCOPE, PATH, UPLOAD_SCOPE, USER, png

REPO = Path(__file__).resolve().parent.parent
VERSIONS = REPO / "src" / "audittrace" / "migrations" / "versions"
INGEST = "audittrace.services.image_ingest"
POLICY_KEY, POLICY_MAX_BYTES, POLICY_ROUTE = "policy/image-ingest/policy.json", 65536, "/system/image-ingest/policy"
PILOT = {"version": 1, "enabled": True, "accepted_formats": ["gif", "jpeg", "png", "tiff", "webp"], "keep_original": False,
         "corpus_max_items": 100, "private_max_items_per_owner": 100}
NOT_VALID = ("missing", "unreadable", "invalid_json", "invalid_schema", "too_large", "stale")
SWITCHES = {"image_ingest_enabled", "image_ingest_accepted_formats", "image_ingest_keep_original"}
CORPUS_IMAGE_READ = "memory:corpus:images:read"
PEER_WRITE, PEER_READ = "memory:corpus:semantic:write", "memory:corpus:semantic:read"
CURATOR, ADMIN, RESTRICTED = "audittrace-curator", "admin-client", "audittrace-restricted"
HEAD_BEFORE = "40953f3f6624"
ITEM_CODES = frozenset({
    "image_empty", "image_too_large", "image_type_mismatch", "image_format_not_supported", "image_svg_not_supported",
    "image_archive_not_supported", "image_pdf_use_documents", "image_heic_not_enabled", "image_format_not_accepted",
    "image_too_many_pixels", "image_decode_failed", "image_decode_timeout", "image_pipeline_unavailable", "image_limit_reached"})
REQUEST_CODES = frozenset({"image_request_too_large", "image_too_many_files", "image_ingest_disabled", "image_pipeline_unavailable"})
LIMIT_REACHED = "The image library holds its maximum of 100 images: ask the administrator to raise the limit."


def _mod(name: str) -> Any:
    return importlib.import_module(name)


def _install(monkeypatch: pytest.MonkeyPatch, outcome: str = "valid", live: int = 0, **over: Any) -> None:
    """Install one policy answer and one live-row count: the two seams the intake asks."""
    policy, limits = _mod(f"{INGEST}.policy"), _mod(f"{INGEST}.limits")
    value = policy.ImageIngestPolicySchema().parse({**PILOT, **over}) if outcome == "valid" else None
    snapshot = _mod("audittrace.services.runtime_config.snapshot").ConfigSnapshot(outcome, value, "a" * 64 if value else None, None, False)

    async def current(*, fresh: bool = False) -> Any:
        return policy.effective(snapshot)

    async def count_live(*args: Any, **kwargs: Any) -> int:
        return live

    monkeypatch.setattr(policy, "current", current)
    monkeypatch.setattr(limits, "count_live", count_live)


def _post(client: Any, n: int, scope: str, **params: str) -> Any:
    files = [("files", (f"{i}.png", png(4 + i, 4), "image/png")) for i in range(n)]
    with identity(USER, scope):
        return client.post(PATH, files=files, params=params, headers=bearer(USER))


# --------------------------------------------------------------------------- runtime policy, no chart value
class TestRuntimePolicy:
    def test_control_the_shared_reader_is_on_main(self) -> None:
        assert set(_mod("audittrace.services.runtime_config.outcomes").OUTCOMES) == {"valid", *NOT_VALID}

    def test_the_key_and_the_size_bound_are_constants_and_the_reader_has_the_contract_arguments(self) -> None:
        policy = _mod(f"{INGEST}.policy")
        assert (policy.POLICY_KEY, policy.POLICY_MAX_BYTES) == (POLICY_KEY, POLICY_MAX_BYTES)
        reader = policy.READER
        assert (reader.key, reader.max_bytes, reader.refresh_s, reader.max_stale_s) == (POLICY_KEY, POLICY_MAX_BYTES, 60, 300)
        assert isinstance(reader.schema, _mod("audittrace.services.runtime_config.schema").ConfigSchema)

    def test_the_pilot_document_parses_to_these_values(self) -> None:
        value = _mod(f"{INGEST}.policy").ImageIngestPolicySchema().parse(PILOT)
        assert (value.enabled, tuple(value.accepted_formats), value.keep_original, value.corpus_max_items, value.private_max_items_per_owner) == (
            True, ("gif", "jpeg", "png", "tiff", "webp"), False, 100, 100)

    @pytest.mark.parametrize("document", [
        {**PILOT, "version": 2}, {**PILOT, "accepted_formats": ["png", "heic"]}, {**PILOT, "accepted_formats": []}, {**PILOT, "corpus_max_items": 0},
        {**PILOT, "private_max_items_per_owner": -1}, {**PILOT, "enabled": "yes"}, {**PILOT, "max_pixels": 10 ** 9},
        {k: v for k, v in PILOT.items() if k != "corpus_max_items"}, [], "text"],
        ids=["version", "format_outside_the_decoder_list", "no_format", "cap_zero", "cap_negative", "enabled_not_a_boolean", "unknown_key",
             "missing_cap", "not_an_object", "a_string"])
    def test_a_violation_is_a_schema_error(self, document: Any) -> None:
        with pytest.raises(_mod("audittrace.services.runtime_config.errors").SchemaError):
            _mod(f"{INGEST}.policy").ImageIngestPolicySchema().parse(document)

    @pytest.mark.parametrize("outcome", NOT_VALID)
    def test_every_outcome_that_is_not_valid_closes_the_intake(self, outcome: str) -> None:
        snapshot = _mod("audittrace.services.runtime_config.snapshot").ConfigSnapshot(outcome, None, None, None, False)
        effective = _mod(f"{INGEST}.policy").effective(snapshot)
        assert (effective.enabled, effective.outcome, effective.sha256) == (False, outcome, None)

    @pytest.mark.parametrize(("outcome", "over"), [("missing", {}), ("stale", {}), ("valid", {"enabled": False})], ids=["missing", "stale", "switched_off"])
    def test_a_closed_intake_answers_503_with_its_code_and_stores_nothing(self, client: Any, monkeypatch: pytest.MonkeyPatch, outcome: str, over: dict[str, Any]) -> None:
        _install(monkeypatch, outcome, **over)
        answer = _post(client, 1, UPLOAD_SCOPE)
        assert answer.status_code == 503, answer.text
        assert answer.json().get("code") == "image_ingest_disabled" and "items" not in answer.json()

    def test_no_switch_is_a_setting_and_the_chart_renders_none(self) -> None:
        fields = set(Settings.model_fields)
        assert "image_ingest_max_request_bytes" in fields, "the work unit is not built"
        assert SWITCHES & fields == set()
        (deployment,) = [d for d in render_cell("c0-defaults") if d.get("kind") == "Deployment" and d["metadata"]["name"] == "audittrace-memory-server"]
        names = {e["name"] for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
        assert [n for n in sorted(names) if n.startswith("AUDITTRACE_IMAGE_INGEST_")] == []

    def test_the_policy_is_read_and_written_by_the_administrator_only(self, app: Any, client: Any) -> None:
        methods = {m.upper() for m in app.openapi()["paths"].get(POLICY_ROUTE, {})}
        assert methods == {"GET", "PUT"}
        with identity(USER, f"{UPLOAD_SCOPE} {CORPUS_IMAGE_SCOPE}"):
            refused = client.put(POLICY_ROUTE, json=PILOT, headers=bearer(USER))
        assert refused.status_code == 403 and "audittrace:admin" in refused.text

    @pytest.mark.parametrize(("stored", "status", "order"), [(7, 200, ["row:success", "write"]), (None, 503, ["row:success", "row:failed"])], ids=["recorded", "not_recorded"])
    def test_a_policy_write_is_recorded_before_it_is_stored(self, client: Any, monkeypatch: pytest.MonkeyPatch, stored: int | None, status: int, order: list[str]) -> None:
        route = _mod("audittrace.routes.image_ingest_policy")
        _install(monkeypatch, "missing")
        seen, records = [], []

        async def persist(*args: Any, **kwargs: Any) -> int | None:
            seen.append(f"row:{kwargs['status']}")
            records.append(json.loads(kwargs["web_search"]))
            assert kwargs["event_class"] == "policy_change"
            return stored

        monkeypatch.setattr(route, "_persist_interaction", persist)
        monkeypatch.setattr(route.store, "write_object", lambda key, data: seen.append("write") or "etag")
        with identity(USER, "audittrace:admin"):
            answer = client.put(POLICY_ROUTE, json=PILOT, headers=bearer(USER))
        assert (answer.status_code, seen) == (status, order), answer.text
        assert (records[0]["kind"], records[0]["old"]["outcome"], records[0]["document"]) == ("image_ingest_policy_change", "missing", PILOT)

    def test_the_row_of_an_accepted_image_names_the_policy_that_admitted_it(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from audittrace.db import models

        _install(monkeypatch)
        assert "policy_sha256" in getattr(models, "ImageItem").__table__.columns
        assert _post(client, 1, UPLOAD_SCOPE).status_code == 202


# --------------------------------------------------------------------------- the pilot cap (operator 2026-12-27)
class TestCap:
    def test_the_message_is_this_text(self) -> None:
        assert _mod(f"{INGEST}.refusal_messages").message_for("image_limit_reached", max_items=100) == LIMIT_REACHED

    @pytest.mark.parametrize(("live", "n", "status", "codes"), [
        (0, 2, 202, [None, None]), (99, 3, 202, [None, "image_limit_reached", "image_limit_reached"]),
        (100, 1, 422, ["image_limit_reached"]), (250, 2, 422, ["image_limit_reached", "image_limit_reached"])],
        ids=["room", "one_place_left", "full", "over_after_the_cap_was_lowered"])
    def test_the_corpus_never_grows_past_the_cap(self, client: Any, monkeypatch: pytest.MonkeyPatch, live: int, n: int, status: int, codes: list[str | None]) -> None:
        _install(monkeypatch, live=live)
        answer = _post(client, n, CORPUS_IMAGE_SCOPE, tier="corpus")
        assert answer.status_code == status, answer.text
        assert [i.get("code") for i in answer.json()["items"]] == codes
        assert all(i["message"] == LIMIT_REACHED for i in answer.json()["items"] if i.get("code"))

    def test_the_private_cap_is_its_own_number(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        _install(monkeypatch, live=5, private_max_items_per_owner=5)
        answer = _post(client, 1, UPLOAD_SCOPE)
        assert answer.status_code == 422 and answer.json()["items"][0]["code"] == "image_limit_reached"

    def test_what_counts_is_every_row_that_holds_or_may_still_hold_an_object(self) -> None:
        limits = _mod(f"{INGEST}.limits")
        assert limits.LIVE_STATES == frozenset({"pending_scan", "stored"})
        assert list(inspect.signature(limits.count_live).parameters) == ["session", "tier", "owner_user_id"]
        assert "pg_advisory_xact_lock" in inspect.getsource(limits)


# --------------------------------------------------------------------------- scopes by tier; the curator client
@cache
def _realm() -> dict[str, Any]:
    docs = helm_template((*BASE_SET, "vault.enabled=false", "webui.enabled=true", "webui.publicOrigin=https://h.invalid",
                          "keycloak.hostnameUrl=https://h.invalid/auth"))
    (config,) = [d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"].endswith("keycloak-realm")]
    return dict(json.loads(config["data"]["realm.json"]))


def _holders(scope: str) -> tuple[list[str], list[str]]:
    clients = _realm()["clients"]
    return (sorted(c["clientId"] for c in clients if scope in (c.get("optionalClientScopes") or [])),
            sorted(c["clientId"] for c in clients if scope in (c.get("defaultClientScopes") or [])))


class TestScopes:
    def test_only_the_curator_role_can_obtain_a_corpus_image_scope(self) -> None:
        mapped = {m["clientScope"]: m["roles"] for m in _realm()["scopeMappings"] if "clientScope" in m}
        assert (mapped.get(CORPUS_IMAGE_SCOPE), mapped.get(CORPUS_IMAGE_READ)) == (["corpus-curator"], ["corpus-curator"])

    def test_control_the_curator_client_holds_the_corpus_scopes_of_today(self) -> None:
        assert _holders(PEER_WRITE) == ([ADMIN, CURATOR], []) and _holders(PEER_READ) == ([ADMIN], [CURATOR])

    def test_control_a_corpus_write_scope_is_privileged_by_pattern_and_a_bare_string_is_not_a_list(self) -> None:
        """The base test passed the scope as a bare string: the function iterates it by character."""
        assert is_privileged_scope([CORPUS_IMAGE_SCOPE]) is True and is_privileged_scope(CORPUS_IMAGE_SCOPE) is False
        assert is_privileged_scope([CORPUS_IMAGE_READ]) is False

    def test_both_corpus_image_scopes_are_in_the_catalogue(self) -> None:
        assert {CORPUS_IMAGE_SCOPE, CORPUS_IMAGE_READ} <= set(auth.ALL_SCOPES)

    def test_the_curator_and_the_administrator_hold_them_like_their_peers_and_nobody_else_does(self) -> None:
        declared = [s["name"] for s in _realm()["clientScopes"]]
        assert {CORPUS_IMAGE_SCOPE, CORPUS_IMAGE_READ} <= set(declared)
        # ruling 2026-12-29: also offered (optional, role-gated) to the device-flow client
        device = "audittrace-opencode"
        assert (_holders(CORPUS_IMAGE_SCOPE), _holders(CORPUS_IMAGE_READ)) == (
            ([ADMIN, CURATOR, device], []),
            ([ADMIN, device], [CURATOR]),
        )

    def test_the_restricted_client_holds_no_image_scope_at_all(self) -> None:
        (restricted,) = [c for c in _realm()["clients"] if c["clientId"] == RESTRICTED]
        held = set(restricted.get("defaultClientScopes") or []) | set(restricted.get("optionalClientScopes") or [])
        assert CORPUS_IMAGE_SCOPE in [s["name"] for s in _realm()["clientScopes"]]
        assert held & {CORPUS_IMAGE_SCOPE, CORPUS_IMAGE_READ, UPLOAD_SCOPE} == set()

    def test_the_curator_does_not_hold_the_private_upload_scope(self) -> None:
        assert CORPUS_IMAGE_SCOPE in [s["name"] for s in _realm()["clientScopes"]]
        assert CURATOR not in [c for kind in _holders(UPLOAD_SCOPE) for c in kind]

    @pytest.mark.parametrize(("scope", "tier", "status", "named"), [
        (CORPUS_IMAGE_SCOPE, "corpus", 202, None), (CORPUS_IMAGE_SCOPE, "private", 403, UPLOAD_SCOPE),
        (f"{UPLOAD_SCOPE} {CORPUS_IMAGE_READ}", "corpus", 403, CORPUS_IMAGE_SCOPE), (UPLOAD_SCOPE, "private", 202, None)],
        ids=["curator_to_corpus", "curator_to_private", "read_scope_is_not_write", "console_to_private"])
    def test_each_tier_asks_for_its_own_scope_and_only_that(self, client: Any, monkeypatch: pytest.MonkeyPatch, scope: str, tier: str, status: int, named: str | None) -> None:
        _install(monkeypatch)
        answer = _post(client, 1, scope, tier=tier)
        assert answer.status_code == status, answer.text
        assert named is None or named in answer.text


# --------------------------------------------------------------------------- S1, R4: the migration contract
def _revisions() -> dict[str, tuple[str | None, str]]:
    out = {}
    for path in sorted(VERSIONS.glob("*.py")):
        text = path.read_text()
        revision = re.search(r'^revision(?:: [^=]+)? = "([0-9a-f]+)"', text, re.M)
        down = re.search(r'^down_revision(?:: [^=]+)? = (?:"([0-9a-f]+)"|None)', text, re.M)
        if revision and down:
            out[revision.group(1)] = (down.group(1), " ".join(text.split()))
    return out


class TestMigration:
    def test_one_revision_follows_the_head_and_carries_the_grant_contract(self) -> None:
        revisions = _revisions()
        after = [(r, text) for r, (down, text) in revisions.items() if down == HEAD_BEFORE]
        assert len(after) == 1, f"{len(after)} revisions follow {HEAD_BEFORE}"
        text = after[0][1]
        for needle in ("REVOKE DELETE, UPDATE ON image_scan_tracking FROM audittrace_app",
                       "GRANT UPDATE (published_at_ms, settled_at_ms) ON image_scan_tracking TO audittrace_app",
                       "FORCE ROW LEVEL SECURITY"):
            assert needle in text, needle

    def test_the_tracking_row_belongs_to_its_image_item(self) -> None:
        from audittrace.db import models

        table = getattr(models, "ImageScanTracking").__table__
        (key,) = table.columns["scan_id"].foreign_keys
        assert (key.target_fullname, key.ondelete) == ("image_items.id", "CASCADE")


# --------------------------------------------------------------------------- S4: the spool is bounded
class TestSpoolBound:
    @pytest.mark.parametrize("cell", ["c0-defaults", "c4-vault-console"])
    def test_tmp_is_a_volume_with_a_size_limit(self, cell: str) -> None:
        (deployment,) = [d for d in render_cell(cell) if d.get("kind") == "Deployment" and d["metadata"]["name"] == "audittrace-memory-server"]
        spec = deployment["spec"]["template"]["spec"]
        (container,) = [c for c in spec["containers"] if c["name"] == "memory-server"]
        assert [v for v in spec["volumes"] if v["name"] == "tmp"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}]
        assert [m for m in container["volumeMounts"] if m["name"] == "tmp"] == [{"name": "tmp", "mountPath": "/tmp"}]

    def test_the_bound_is_four_requests_at_the_ceiling(self) -> None:
        fields = Settings.model_fields
        assert fields["image_ingest_request_concurrency"].default == 4
        assert 4 * fields["image_ingest_max_request_bytes"].default < 1024 ** 3 // 4

    async def test_a_fifth_image_request_waits_before_its_body_is_read(self) -> None:
        """Structural: four requests block inside the application; the fifth has not reached it."""
        assert "image_ingest_request_concurrency" in Settings.model_fields, "the work unit is not built"
        release, entered, inside = asyncio.Event(), asyncio.Event(), 0

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            nonlocal inside
            inside += 1
            if inside == 4:
                entered.set()
            await release.wait()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            return None

        middleware = MemoryBodyLimitMiddleware(inner)
        scope = {"type": "http", "method": "POST", "path": PATH, "headers": [(b"content-length", b"10")]}
        tasks = [asyncio.create_task(middleware(dict(scope), receive, send)) for _ in range(5)]
        await asyncio.wait_for(entered.wait(), 30)
        await asyncio.sleep(0)
        assert inside == 4
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 30)
        assert inside == 5


    async def test_a_body_that_never_completes_frees_its_place(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert Settings.model_fields["image_ingest_body_timeout_seconds"].default == 300
        from audittrace import config

        monkeypatch.setenv("AUDITTRACE_IMAGE_INGEST_BODY_TIMEOUT_SECONDS", "0")
        config.get_settings.cache_clear()
        statuses: list[int] = []

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            if scope["silent"]:
                await receive()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def never() -> dict[str, Any]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        middleware = MemoryBodyLimitMiddleware(inner)
        scope = {"type": "http", "method": "POST", "path": PATH, "headers": []}
        await asyncio.wait_for(asyncio.gather(*[middleware({**scope, "silent": i < 4}, never, send) for i in range(5)]), 30)
        assert sorted(statuses) == [204, 408, 408, 408, 408]


# --------------------------------------------------------------------------- B2: one vocabulary
class TestOneVocabulary:
    def test_item_codes_and_request_codes_are_two_closed_sets_with_one_name_each(self) -> None:
        codes = _mod(f"{INGEST}.refusal_codes")
        assert (codes.ITEM_CODES, codes.REQUEST_CODES) == (ITEM_CODES, REQUEST_CODES)
        assert not hasattr(codes, "IMAGE_REFUSAL_CODES") and not hasattr(codes, "message_for")

    def test_an_unavailable_pipeline_is_a_failed_row_and_every_other_code_a_refused_one(self) -> None:
        states = _mod(f"{INGEST}.states")
        assert {code: states.state_for_code(code) for code in sorted(ITEM_CODES)} == {
            code: ("failed" if code == "image_pipeline_unavailable" else "refused") for code in sorted(ITEM_CODES)}

    def test_the_item_key_is_image_id(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        _install(monkeypatch)
        answer = _post(client, 1, UPLOAD_SCOPE)
        assert answer.status_code == 202, answer.text
        assert set(answer.json()["items"][0]) == {"index", "image_id", "status", "tier", "sha256_original", "code", "message"}

    def test_one_file_too_many_refuses_the_request_before_any_item(self, client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        _install(monkeypatch)
        answer = _post(client, Settings.model_fields["image_ingest_max_files"].default + 1, UPLOAD_SCOPE)
        assert answer.status_code == 413, answer.text
        assert answer.json().get("code") == "image_too_many_files" and "items" not in answer.json()
