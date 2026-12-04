"""Neuter runner of the IMAGES-AUDITED build: each neuter edits ONE guard, runs the tests
that must go RED, restores the file byte for byte (sha256 checked) and records the result.

usage: PYTHONPATH=$PWD/src .venv/bin/python evidence/2026-12-01-images-audited/neuters.py [ID ...]
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
S = "src/audittrace/"
# id: (file, old, new, occurrence, pytest args, what must be RED)
NEUTERS: dict[str, tuple[str, str, str, int, list[str], str]] = {
    "N01-ignore-images_url": (
        S + "services/images/route.py",
        "    if not settings.images_url:\n        raise _not_configured()\n",
        "",
        1,
        ["tests/test_images_route.py", "-k", "TestAC1"],
        "AC1",
    ),
    "N02-relay-upstream-4xx-status": (
        S + "services/images/upstream.py",
        '            "images_upstream_rejected",\n            400,',
        '            "images_upstream_rejected",\n            status,',
        1,
        ["tests/test_images_route.py", "-k", "ACC4a"],
        "AC-C4a",
    ),
    "N03-declared-type-not-magic-bytes": (
        S + "services/images/image_digest.py",
        '    if data.startswith(b"\\xff\\xd8\\xff"):\n        return "image/jpeg"\n    if data.startswith(_PNG):\n        return "image/png"',
        '    if data.startswith(b"\\xff\\xd8\\xff") or data.startswith(_PNG):\n        return "image/jpeg"',
        1,
        ["tests/test_images_route.py", "-k", "mime"],
        "AC3 mime from bytes",
    ),
    "N04-store-the-image-in-the-row": (
        S + "routes/images.py",
        "            answer=digest.revised_prompt,",
        "            answer=body.decode(),",
        1,
        ["tests/test_images_route.py", "-k", "AC3"],
        "AC3 no bytes/base64 in the row",
    ),
    "N05-copy-pasted-matcher": (
        S + "services/images/route.py",
        "from audittrace.routes._model_route import resolve_chat_upstream, upstream_host\n",
        "from audittrace.routes._model_route import upstream_host\n\n\ndef _copy(model, routes, default):\n    for p, u in routes.items():\n        if model.lower().startswith(p.lower()):\n            return u\n    return default\n",
        1,
        ["tests/test_images_route.py", "-k", "shared_matcher"],
        "AC6 shared matcher",
    ),
    "N06-send-without-key-on-unset-env": (
        S + "services/images/route.py",
        "if not route.base_url or (route.api_key_env and not key):",
        "if not route.base_url:",
        1,
        ["tests/test_images_route.py", "-k", "O7"],
        "O7 fail closed",
    ),
    "N07-drop-the-stream-cap": (
        S + "services/images/upstream.py",
        "        if total > limit:",
        "        if False:",
        1,
        ["tests/test_images_route.py", "-k", "past_the_cap"],
        "S4 cap while streaming",
    ),
    "N08-raw-sub-as-user": (
        S + "services/images/request.py",
        "    return hashlib.sha256(sub.encode()).hexdigest()[:16]",
        "    return sub",
        1,
        ["tests/test_images_route.py", "-k", "pseudonym"],
        "S5 pseudonym",
    ),
    "N09-drop-bound_message_id": (
        S + "routes/images.py",
        "        scope.enter_context(bound_message_id(header_message_id(request)))\n",
        "",
        1,
        ["tests/test_images_route.py", "-k", "ACB1e"],
        "AC-B1e server half",
    ),
    "N10-remove-the-suppression": (
        S + "services/images/upstream.py",
        "            with suppress_http_instrumentation():",
        '            with __import__("contextlib").nullcontext():',
        1,
        ["tests/test_images_trace_headers.py"],
        "AC-C6",
    ),
    "N11-add-an-outbound-header-name": (
        S + "services/images/upstream.py",
        '    headers = {"Content-Type": "application/json"}',
        '    headers = {"Content-Type": "application/json", "X-Request-Source": "audittrace"}',
        1,
        ["tests/test_images_trace_headers.py"],
        "AC-C6 allow-list equality",
    ),
    "N12-digest-on-the-loop": (
        S + "routes/images.py",
        "            digest = await asyncio.to_thread(digest_response, body)",
        "            digest = digest_response(body)",
        1,
        ["tests/test_images_event_loop.py"],
        "AC9",
    ),
    "N13-output_media-into-CONTENT_FIELDS": (
        S + "integrity.py",
        '    "event_class",\n)',
        '    "event_class",\n    "output_media",\n)',
        1,
        ["tests/test_integrity_evidence.py", "tests/test_images_integrity.py"],
        "AC-C1d",
    ),
    "N14-drop-the-rows-ordering": (
        S + "routes/evidence.py",
        "            rows=list(reversed(newest_first)),",
        "            rows=newest_first,",
        1,
        ["tests/test_images_evidence_rows.py"],
        "AC-B2 ordering",
    ),
    "N15-keep-limit-1": (
        S + "routes/evidence.py",
        "                    .limit(EVIDENCE_ROWS_MAX)",
        "                    .limit(1)",
        1,
        ["tests/test_images_evidence_rows.py"],
        "AC-B2 limit(1)",
    ),
    "N16-remove-the-bound": (
        S + "routes/evidence.py",
        "                    .limit(EVIDENCE_ROWS_MAX)",
        "                    .limit(100000)",
        1,
        ["tests/test_images_evidence_rows.py"],
        "AC-C7a",
    ),
    "N17-newest-integrity-for-every-row": (
        S + "services/evidence/compose.py",
        '            {"interaction": interaction_view(r), "integrity": integrity_block(r)}',
        '            {"interaction": interaction_view(r), "integrity": integrity_block(row)}',
        1,
        ["tests/test_images_evidence_rows.py"],
        "AC-C7c",
    ),
    "N18-drop-the-owner-filter": (
        S + "routes/evidence.py",
        "        own = InteractionRow.user_id == caller_id\n",
        "        own = InteractionRow.id > 0\n",
        1,
        ["tests/test_images_evidence_rows.py", "tests/test_evidence_routes.py", "-k", "other_users_row or other_user_equals"],
        "AC-C7b",
    ),
    "N19-drop-output_media-from-the-list-model": (
        S + "models.py",
        "    output_media: dict[str, Any] | None = Field(",
        "    output_media_dropped: dict[str, Any] | None = Field(",
        1,
        ["tests/test_images_route.py", "-k", "O8"],
        "O8",
    ),
    "N20-route-literal-back-to-chat": (
        S + "routes/_refusal_request.py",
        '    route: Literal["chat", "images"]',
        '    route: Literal["chat"]',
        1,
        ["tests/test_refusal_ingest.py", "-k", "images or other_route"],
        "AC-C2a",
    ),
    "N21-timeout-default-120": (
        S + "config.py",
        "    images_upstream_timeout_s: float = 90.0",
        "    images_upstream_timeout_s: float = 120.0",
        1,
        ["tests/test_images_route.py", "-k", "ACA3"],
        "AC-A3",
    ),
    "N22-a-ninth-failure-code": (
        S + "services/images/errors.py",
        '        "images_bad_upstream_body",\n    }',
        '        "images_bad_upstream_body",\n        "images_a_ninth_code",\n    }',
        1,
        ["tests/test_images_route.py", "-k", "ACC4b"],
        "AC-C4b",
    ),
    "N23-042-guard-counts-zero": (
        S + "migrations/versions/042_add_interactions_output_media.py",
        "    recorded = _count_image_rows(forced)",
        "    recorded = 0",
        1,
        ["tests/test_alembic_output_media.py", "tests/test_alembic_output_media_downgrade_guard_pg.py"],
        "AC-C1e guard",
    ),
    "N24a-042-drop-the-FORCE-lift-only": (
        S + "migrations/versions/042_add_interactions_output_media.py",
        '        if forced:\n            op.execute("ALTER TABLE interactions NO FORCE ROW LEVEL SECURITY")\n',
        "",
        1,
        ["tests/test_alembic_output_media_downgrade_guard_pg.py", "-k", "not Neuter"],
        "AC-C1e O3: measured outcome of dropping ONLY the FORCE lift",
    ),
    "N24b-042-drop-FORCE-lift-and-row_security-off": (
        S + "migrations/versions/042_add_interactions_output_media.py",
        '        if forced:\n            op.execute("ALTER TABLE interactions NO FORCE ROW LEVEL SECURITY")\n        op.execute("SET LOCAL row_security = off")\n',
        "        pass\n",
        1,
        ["tests/test_alembic_output_media_downgrade_guard_pg.py", "-k", "not Neuter"],
        "AC-C1e O3: measured outcome of dropping BOTH (the spec's predicted 'counts 0 and drops')",
    ),
    "B01-send-literal-chat": (
        "bff/refusal_record.py",
        '        "route": route,',
        '        "route": "chat",',
        1,
        ["tests/bff/test_images_route.py", "-k", "missing_scope or ACC2c or refusal"],
        "AC-B1b / AC-C2c recorder route",
    ),
    "B02-default-the-403-to-the-image-text": (
        "bff/chat_caller_scope.py",
        '    what = "use chat" if route == "chat" else "generate images"',
        '    what = "generate images"',
        1,
        ["tests/bff/test_images_route.py", "-k", "byte_equal"],
        "AC-C2b",
    ),
    "B03-drop-an-image-wording": (
        "bff/images_refusals.py",
        '    "internal_error": (',
        '    "internal_errorX": (',
        1,
        ["tests/bff/test_images_route.py", "-k", "ACC2c"],
        "AC-C2c catalogue coverage",
    ),
    "B04-exchange-only-audittrace-query": (
        "bff/app.py",
        "                requested_scope=CHAT_SCOPE_STRING,",
        '                requested_scope="audittrace:query",',
        2,
        ["tests/bff/test_images_route.py", "-k", "ACC3"],
        "AC-C3",
    ),
    "B05-forward-the-inbound-token": (
        "bff/app.py",
        "            return await proxy_images_generations(\n                raw_body,\n                content_type,\n                minted_token,",
        "            return await proxy_images_generations(\n                raw_body,\n                content_type,\n                token,",
        1,
        ["tests/bff/test_images_route.py", "-k", "ACB1d"],
        "AC-B1d",
    ),
    "B06-drop-the-message-id": (
        "bff/app.py",
        '                message_id=request.headers.get("x-audittrace-message-id"),',
        "                message_id=None,",
        2,
        ["tests/bff/test_images_route.py", "-k", "ACB1e"],
        "AC-B1e BFF",
    ),
    "B07-a-failing-record-raises": (
        "bff/refusal_record.py",
        '    logger.warning("chat.refusal_record_failed code=%s outcome=%s", code, outcome)',
        '    raise RuntimeError("record failed")',
        1,
        ["tests/bff/test_images_route.py", "-k", "ACC2d"],
        "AC-C2d",
    ),
    "B08-route-gets-a-default": (
        "bff/refusal_record.py",
        "    *,\n    route: RouteName,\n    code: str,",
        '    *,\n    route: RouteName = "chat",\n    code: str,',
        1,
        ["tests/bff/test_images_route.py", "-k", "NeverDefaulted"],
        "section 3 no default",
    ),
    "B09-last-resort-forgets-the-route": (
        "bff/chat_last_resort.py",
        "                        route=route,\n",
        "",
        1,
        ["tests/bff/test_images_route.py", "-k", "last_resort or ACC2c"],
        "AC-C2c O5 last resort",
    ),
    "N25-output_media-out-of-the-optional-tuple": (
        S + "integrity.py",
        '_OPTIONAL_CONTENT_FIELDS: tuple[str, ...] = ("input_media", "output_media")',
        '_OPTIONAL_CONTENT_FIELDS: tuple[str, ...] = ("input_media",)',
        1,
        ["tests/test_images_integrity.py", "tests/test_integrity_evidence.py"],
        "AC4 / AC-C1c",
    ),
    "N26-drop-the-size-check": (
        S + "services/images/request.py",
        '    if "size" in payload and payload["size"] not in settings.images_allowed_sizes:',
        '    if False:',
        1,
        ["tests/test_images_route.py", "-k", "AC5"],
        "AC5 size",
    ),
    "N27-route-needs-no-scope": (
        S + "routes/images.py",
        '    _auth: dict[str, Any] = Security(validate_jwt, scopes=["audittrace:query"]),',
        '    _auth: dict[str, Any] = Security(validate_jwt, scopes=[]),',
        1,
        ["tests/test_images_route.py", "-k", "AC7"],
        "AC7 scope",
    ),
    "N28-key-into-a-span-attribute": (
        S + "routes/images.py",
        '        attributes["server.address"] = route.host',
        '        attributes["server.address"] = route.host\n        attributes["debug.key"] = route.api_key',
        1,
        ["tests/test_images_trace_headers.py"],
        "AC8 fail-closed redaction",
    ),
    "N29-error-envelope-without-the-openai-keys": (
        S + "routes/images.py",
        "        content=_openai_error_body(",
        "        content=dict(detail=error.message) or _openai_error_body(",
        1,
        ["tests/test_images_route.py", "-k", "AC10 or AC5"],
        "AC10 error envelope",
    ),
    "N30-the-success-body-is-not-byte-identical": (
        S + "routes/images.py",
        '    return Response(content=body, media_type="application/json")',
        '    return Response(content=body + b" ", media_type="application/json")',
        1,
        ["tests/test_images_route.py", "-k", "AC2"],
        "AC2 byte-identical",
    ),
    "N31-image_gen-out-of-the-event-class-set": (
        S + "routes/memory_scan.py",
        "        EVENT_CLASS_IMAGE_GEN,\n    }",
        "    }",
        1,
        ["tests/test_memory_routes.py", "-k", "TestEventClassValues"],
        "S1",
    ),
    "N32-store-an-overlong-prompt": (
        S + "services/images/request.py",
        "    if isinstance(prompt, str) and len(prompt) <= settings.images_max_prompt_chars:",
        "    if isinstance(prompt, str):",
        1,
        ["tests/test_images_route.py", "-k", "overlong"],
        "S4 prompt never stored",
    ),
    "N33-metric-label-is-the-callers-model": (
        S + "routes/images.py",
        '    record_generation(route.label, "success")',
        '    record_generation(model, "success")',
        1,
        ["tests/test_images_route.py", "-k", "metric_label"],
        "S6",
    ),
    "N34-do-not-force-b64_json": (
        S + "services/images/request.py",
        '    body["response_format"] = B64\n',
        "",
        1,
        ["tests/test_images_route.py", "-k", "forced"],
        "S9",
    ),
    "N35-no-images.generate-span": (
        S + "routes/images.py",
        '    with telemetry.start_span("images.generate"):',
        '    with contextlib.nullcontext():',
        1,
        ["tests/test_images_trace_headers.py", "-k", "keep_the_trace"],
        "AC-C6b",
    ),
    "N36-the-one-field-recipe-text": (
        S + "services/evidence/integrity_view.py",
        "for name in ('input_media', \"\n    \"'output_media'): if interaction.get(name)",
        "if interaction.get('input_media')",
        1,
        ["tests/test_integrity_evidence.py", "-k", "hash_inputs"],
        "O4 recipe text",
    ),
    "N37-decode-without-the-shared-decoder": (
        S + "services/images/response_digest.py",
        "from audittrace.media.digest import _decode\n",
        "import base64\n\n\ndef _decode(p):\n    return base64.b64decode(p)\n",
        1,
        ["tests/test_images_route.py", "-k", "S7"],
        "S7 shared decoder",
    ),
    "B13-the-evidence-relay-alters-the-body": (
        "bff/console_evidence_proxy.py",
        "            yield chunk\n    finally:",
        "            yield chunk.replace(b'\"rows\"', b'\"rowz\"')\n    finally:",
        1,
        ["tests/bff/test_images_route.py", "-k", "ACC7d"],
        "AC-C7d",
    ),
    "B10-no-scope-pre-check": (
        "bff/app.py",
        "        missing = missing_chat_scopes(inbound_scopes)\n        if missing:\n            return refusal_record.attach(\n                insufficient_scope_response(inbound_sub, missing, route=\"images\"),",
        "        missing = []\n        if missing:\n            return refusal_record.attach(\n                insufficient_scope_response(inbound_sub, missing, route=\"images\"),",
        1,
        ["tests/bff/test_images_route.py", "-k", "ACB1bA"],
        "AC-B1b pre-check",
    ),
    "B11-no-last-resort-on-the-image-route": (
        "bff/app.py",
        '    @last_resort_for("images")\n',
        "",
        1,
        ["tests/bff/test_images_route.py", "-k", "ACC2c"],
        "AC-C2c O5",
    ),
    "B12-exchange-failure-mapped-to-upstream-unavailable": (
        "bff/app.py",
        "                refuse(\n                    for_exchange_failure(exc.failure),\n                    request.headers,\n                    sub=inbound_sub,\n                    cause=exc,\n                    route=\"images\",",
        "                refuse(\n                    UPSTREAM_UNAVAILABLE,\n                    request.headers,\n                    sub=inbound_sub,\n                    cause=exc,\n                    route=\"images\",",
        1,
        ["tests/bff/test_images_route.py", "-k", "ACB1c"],
        "AC-B1c",
    ),
}


def run(name: str) -> tuple[str, str]:
    file, old, new, occurrence, args, expect = NEUTERS[name]
    path = ROOT / file
    original = path.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    text = original.decode()
    parts = text.split(old)
    if len(parts) <= occurrence:
        return "NOT-APPLIED", f"pattern occurrence {occurrence} not found in {file}"
    edited = old.join(parts[:occurrence]) + new + old.join(parts[occurrence:])
    started = time.time()
    try:
        path.write_text(edited)
        proc = subprocess.run(
            [str(ROOT / ".venv/bin/pytest"), *args, "-q", "--no-cov", "-p", "no:cacheprovider", *([] if os.environ.get("NEUTER_NOX") else ["-x"]), "-q"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=900,
        )
    finally:
        path.write_bytes(original)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, "restore failed"
    tail = [
        line[:220]
        for line in proc.stdout.splitlines()
        if line.startswith(("FAILED", "ERROR tests")) or " passed" in line or " failed" in line
    ]
    verdict = "RED" if proc.returncode != 0 else "GREEN(!)"
    shown = tail if os.environ.get("NEUTER_NOX") else tail[-3:]
    return verdict, f"{expect} | {' ; '.join(shown)} | {time.time() - started:.0f}s"


if __name__ == "__main__":
    wanted = sys.argv[1:] or list(NEUTERS)
    for name in wanted:
        verdict, detail = run(name)
        print(f"{name}: {verdict} :: {detail}", flush=True)
