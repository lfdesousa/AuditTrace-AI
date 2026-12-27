"""Regression guards for ``webui/index.html`` auth-state handling.

Two papercut bugs surfaced during the 2026-05-16 EOD WebUI
walkthrough that both wedged the SPA silently for an end user:

1. **Stale-token "logged in" state.** Page load restored the JWT
   from ``localStorage`` and switched UI to authenticated state
   *without* checking ``exp``. A 12-day-expired token showed
   "logged in" until the first API call returned 401.

2. **State-mismatch URL not stripped.** When the OIDC callback
   fired with ``?code=&state=`` but ``state`` did not match the
   stored value, the SPA logged an error and returned *without
   stripping the URL params*. Next reload re-triggered the same
   mismatch, infinitely.

These tests pin the bootstrap exp-check (``tokenIsValid``) and the
``history.replaceState`` calls on the two error branches so a
later refactor cannot silently revive either wedge.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

WEBUI_HTML = Path(__file__).resolve().parents[1] / "webui" / "index.html"


@pytest.fixture(scope="module")
def webui_source() -> str:
    return WEBUI_HTML.read_text(encoding="utf-8")


def test_token_is_valid_helper_defined(webui_source: str) -> None:
    """``tokenIsValid`` must exist — bootstrap depends on it to
    decide whether a stored ``access_token`` is still usable.
    """
    assert "function tokenIsValid(token)" in webui_source, (
        "tokenIsValid helper missing — bootstrap will fall back "
        "to showing stale-token 'logged in' state."
    )
    # It must actually consult `exp`, not just be a no-op stub.
    helper_block = webui_source.split("function tokenIsValid(token)", 1)[1].split(
        "}", 1
    )[0]
    assert "c.exp" in helper_block, "tokenIsValid must check claims.exp"
    assert "Date.now()" in helper_block, "tokenIsValid must compare to current time"


def test_bootstrap_gates_show_token_on_validity(webui_source: str) -> None:
    """The bootstrap block restoring a stored token must gate the
    ``showToken`` call on ``tokenIsValid`` AND clear storage on
    expiry. Anything weaker re-introduces bug #1.
    """
    # The historical buggy form was a bare ``if (existing) showToken(existing);``.
    bare_pattern = re.compile(r"if\s*\(\s*existing\s*\)\s*showToken\(existing\)\s*;")
    assert not bare_pattern.search(webui_source), (
        "Bootstrap restores token unconditionally — must gate on tokenIsValid(existing)."
    )
    # The current form must AND the existence check with validity.
    gated_pattern = re.compile(
        r"if\s*\(\s*existing\s*&&\s*tokenIsValid\(existing\)\s*\)"
    )
    assert gated_pattern.search(webui_source), (
        "Bootstrap missing `if (existing && tokenIsValid(existing))` guard."
    )
    # And the expired branch must clear storage so we don't loop.
    assert (
        "SS_clear()"
        in webui_source.split("stored token expired", 1)[1].split(";", 3)[0:3].__str__()
    )


def test_state_mismatch_branch_strips_url(webui_source: str) -> None:
    """When ``state`` mismatch is detected the branch must scrub
    ``?code=&state=`` from the URL before returning. Without the
    scrub, a reload retriggers the same mismatch — bug #2.
    """
    # Slice from the mismatch log line down to the next `return;`.
    mismatch_idx = webui_source.find("state mismatch — possible CSRF")
    assert mismatch_idx != -1, "state-mismatch error log no longer present"
    branch = webui_source[mismatch_idx : mismatch_idx + 400]
    assert "history.replaceState" in branch, (
        "state-mismatch branch missing history.replaceState — URL stays dirty, "
        "reload re-triggers the same mismatch infinitely."
    )
    # The replaceState call must precede the return.
    rs_pos = branch.find("history.replaceState")
    ret_pos = branch.find("return;")
    assert 0 < rs_pos < ret_pos, (
        "history.replaceState must execute before the early return"
    )


def test_token_exchange_failure_strips_url(webui_source: str) -> None:
    """A 4xx/5xx from the token endpoint leaves ``?code=&state=``
    in the URL the same way a state mismatch does. Same fix.
    """
    marker = "token endpoint returned"
    idx = webui_source.find(marker)
    assert idx != -1, "token-endpoint error log no longer present"
    branch = webui_source[idx : idx + 400]
    assert "history.replaceState" in branch, (
        "token-error branch missing history.replaceState — dirty URL survives "
        "a reload and the user lands back in the failing exchange path."
    )


WEBUI_README = WEBUI_HTML.parent / "README.md"

FORM_DEFAULT_COLLECTION = "decisions"
NEW_FORM_LINE = (
    "$('memFormCollection').value = $('semanticCollection').value.trim()"
    f" || '{FORM_DEFAULT_COLLECTION}';"
)
LIST_FIELD_LINES = sorted(
    [
        "$('semanticCollection').addEventListener('change', () => {",
        "const col = $('semanticCollection').value.trim();",
        NEW_FORM_LINE,
    ]
)
LIST_PATH_LINES = [
    "path = '/memory/conversational?limit=100';",
    "path = `/memory/${memCurrentLayer}?include_deleted=${includeDeleted}`;",
    "if (col) path += `&collection=${encodeURIComponent(col)}`;",
]
FORM_FIELD_WRITES = sorted(
    [
        NEW_FORM_LINE,
        "$('memFormCollection').value = col;",
    ]
)
NEW_BRANCH_FORM_FIELD_LINES = [
    NEW_FORM_LINE,
    "$('memFormCollection').readOnly = false;",
]
FORM_FIELD_LINES = sorted(
    [
        *NEW_BRANCH_FORM_FIELD_LINES,
        "$('memFormCollection').value = col;",
        "$('memFormCollection').readOnly = true;",
        "$('memFormCollection').required = isSemantic;",
        "const collection = $('memFormCollection').value.trim();",
    ]
)
COUNTER_LINE = (
    "$('memCounts').textContent = Number.isInteger(data.total)"
    " ? `${memCurrentItems.length} of ${data.total} item(s)`"
    " : `${memCurrentItems.length} item(s)`;"
)
COUNTER_LINES = sorted(
    [
        COUNTER_LINE,
        "$('memCounts').textContent = `error: ${e.message}`;",
    ]
)
LIST_REQUEST_LINES = ["const data = await memApi('GET', path);"]
README_TOTAL_SENTENCE = (
    'On the Semantic tab the total in the counter ("100 of 340 item(s)") is a'
    " floor, not an exact count, when ChromaDB holds more rows without a"
    " manifest entry than the server's discovery read returns."
)


class _Inputs(HTMLParser):
    """Collect the attributes of every ``<input>`` that has an id."""

    def __init__(self) -> None:
        super().__init__()
        self.by_id: dict[str, list[dict[str, str | None]]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        element_id = found.get("id")
        if tag == "input" and element_id:
            self.by_id.setdefault(element_id, []).append(found)


def _input(source: str, element_id: str) -> dict[str, str | None]:
    parser = _Inputs()
    parser.feed(source)
    parser.close()
    found = parser.by_id.get(element_id, [])
    assert len(found) == 1, f"expected one <input id={element_id!r}>, got {len(found)}"
    return found[0]


# One case-insensitive pattern for every script block, whatever its attributes.
_SCRIPT_BLOCK = re.compile(
    r"<script\b[^>]*>(.*?)</script[^>]*>", re.DOTALL | re.IGNORECASE
)
_SCRIPT_OPEN = re.compile(r"<script\b", re.IGNORECASE)
_SCRIPT_CLOSE = re.compile(r"</script\b", re.IGNORECASE)


def _script_lines(source: str) -> list[str]:
    blocks = _SCRIPT_BLOCK.findall(source)
    assert len(blocks) == 1, f"expected one inline script, got {len(blocks)}"
    return [line.strip() for line in blocks[0].splitlines()]


def test_page_holds_exactly_one_bare_script_block(webui_source: str) -> None:
    """Every script pin reads the one ``<script>`` block, so no other shape may exist.

    A second block written ``<SCRIPT>`` or ``<script type="module">`` would
    escape each pin that reads the script text; this pin refuses any opening
    or closing script tag of any case or attributes beyond one bare pair.
    """
    opens = _SCRIPT_OPEN.findall(webui_source)
    closes = _SCRIPT_CLOSE.findall(webui_source)
    assert len(opens) == 1 and webui_source.count("<script>") == 1, (
        "the page must hold exactly one opening script tag, in the exact form "
        f"<script> (found {len(opens)} of any shape, {webui_source.count('<script>')} bare)"
    )
    assert len(closes) == 1 and webui_source.count("</script>") == 1, (
        "the page must hold exactly one closing script tag, in the exact form "
        f"</script> (found {len(closes)} of any shape, {webui_source.count('</script>')} bare)"
    )


def _function_lines(source: str, header: str) -> list[str]:
    """The lines of a top-level function, from its header to its closing brace."""
    lines = _SCRIPT_BLOCK.findall(source)[0].splitlines()
    assert lines.count(header) == 1, f"expected one {header!r}"
    start = lines.index(header)
    end = lines.index("}", start)
    return [line.strip() for line in lines[start : end + 1]]


def test_semantic_list_collection_field_starts_empty(webui_source: str) -> None:
    """No default collection: the list shows every collection the caller may read."""
    value = _input(webui_source, "semanticCollection").get("value")
    assert (value or "") == "", f"list Collection field must start empty, got {value!r}"
    script = _script_lines(webui_source)
    touching = sorted(
        line for line in script if re.search(r"semanticCollection(?!Wrap)", line)
    )
    assert touching == LIST_FIELD_LINES, (
        "the script may touch the list Collection field on these lines only "
        f"(a new write could restore a default): {touching}"
    )


def test_blank_collection_field_sends_no_collection_param(webui_source: str) -> None:
    """A blank field adds nothing to the list path; a set field adds one parameter."""
    body = _function_lines(webui_source, "async function memoryRefresh() {")
    path_lines = [line for line in body if re.search(r"\bpath\s*\+?=(?!=)", line)]
    assert path_lines == LIST_PATH_LINES, (
        f"list path is built differently: {path_lines}"
    )
    assert "const col = $('semanticCollection').value.trim();" in body, (
        "`col` must be the trimmed field and nothing else"
    )
    everywhere = [line for line in _script_lines(webui_source) if "collection=" in line]
    assert everywhere == LIST_PATH_LINES[2:], (
        f"`collection=` may be built on one guarded line only: {everywhere}"
    )


def test_new_form_collection_defaults_to_decisions(webui_source: str) -> None:
    """The form's collection defaults to ``decisions``, in markup and in the script."""
    value = _input(webui_source, "memFormCollection").get("value")
    assert value == FORM_DEFAULT_COLLECTION, f"form collection default is {value!r}"
    script = _script_lines(webui_source)
    writes = sorted(
        line
        for line in script
        if re.search(r"\$\('memFormCollection'\)\.value\s*=(?!=)", line)
    )
    assert writes == FORM_FIELD_WRITES, (
        f"form collection is written differently: {writes}"
    )
    naming = sorted(line for line in script if "memFormCollection" in line)
    assert naming == FORM_FIELD_LINES, (
        "the script may name the form Collection field on these lines only "
        f"(any other accessor could write it): {naming}"
    )


def test_typed_collection_prefills_new_form(webui_source: str) -> None:
    """New opens on the typed collection; ``decisions`` only for a blank field."""
    body = _function_lines(webui_source, "function memoryOpenForm(mode, key) {")
    assert body.count("if (mode === 'new') {") == 1, "expected one New branch"
    start = body.index("if (mode === 'new') {")
    end = body.index("} else {", start)
    new_branch = [line for line in body[start:end] if "memFormCollection" in line]
    assert new_branch == NEW_BRANCH_FORM_FIELD_LINES, (
        "the New branch must take the trimmed list field first and fall back "
        f"to the default, and nothing else: {new_branch}"
    )
    assert _script_lines(webui_source).count(NEW_FORM_LINE) == 1, (
        "the New pre-fill must run in the New branch only"
    )


def test_counter_shows_page_length_of_total(webui_source: str) -> None:
    """The counter reads ``<page length> of <total>``, from the list response."""
    script = _script_lines(webui_source)
    counters = sorted(line for line in script if "memCounts" in line)
    assert counters == COUNTER_LINES, f"counter is written differently: {counters}"
    totals = [line for line in script if re.search(r"\btotal\b", line)]
    assert totals == [COUNTER_LINE], (
        f"the word `total` may appear on the counter line only: {totals}"
    )
    body = _function_lines(webui_source, "async function memoryRefresh() {")
    assert COUNTER_LINE in body, "the counter must be set from the list response"


def test_list_is_one_request_without_limit_or_offset(webui_source: str) -> None:
    """The list is one ``memApi`` call on ``path``; no ``limit`` or ``offset`` is added."""
    body = _function_lines(webui_source, "async function memoryRefresh() {")
    requests = [line for line in body if "memApi(" in line]
    assert requests == LIST_REQUEST_LINES, (
        f"memoryRefresh must make exactly one request, on `path`: {requests}"
    )
    paging = [
        line
        for line in _script_lines(webui_source)
        if re.search(r"limit=|offset=", line)
    ]
    assert paging == LIST_PATH_LINES[:1], (
        f"`limit=` or `offset=` may appear on the conversational path only: {paging}"
    )


def test_readme_says_the_semantic_total_is_a_floor() -> None:
    """``webui/README.md`` carries the one sentence on the counter's total."""
    text = " ".join(WEBUI_README.read_text(encoding="utf-8").split())
    assert README_TOTAL_SENTENCE in text, (
        f"webui/README.md must contain: {README_TOTAL_SENTENCE}"
    )


# ── SPEC webui corpus curator, R4 (WU-C4): tier switch, publish, hosted mode ─────
#
# Text pins like the tests above: no JavaScript runs. Each pin names a guard the
# page must keep and fails when that guard is removed (the build record lists the
# neuter that reddens each one).

BODY_TIER_LINE = "if ($('memFormTierCorpus').checked) body.tier = 'corpus';"
HOSTED_LINES = [
    "$('apiBase').value = location.origin;",
    "$('clientId').value = HOSTED_CLIENT_ID;",
    "$('issuer').value = `${location.origin}/realms/audittrace`;",
    "$('redirectUri').value = `${location.origin}/curator/`;",
    "$('scopes').value = HOSTED_SCOPES;",
]
SS_KEYS = {"access_token", "cfg", "oidc_state", "pkce_verifier"}
STORAGE_LINES = [
    "const SS_get = (k) => localStorage.getItem(SS_NS + k);",
    "const SS_set = (k, v) => localStorage.setItem(SS_NS + k, v);",
    "for (const k of Object.keys(localStorage)) {",
    "if (k.startsWith(SS_NS)) localStorage.removeItem(k);",
]
CLOSED_INTERPOLATIONS = {
    "renderStatusChip(item)",
    "renderResultChip(item.result)",
    "hold",
    "pollHidden",
    "entry.cls",
    "cls",
    "memCurrentLayer",
    "discoveredChip",
    "deletedChip",
    "tierChip(it.tier)",
    "signatureChip(it.signature_status)",
    "fmtUtcMs(it.modified_at_ms)",
    "it.modified_by_user_id ? '…' : ''",
    "it.summarized_at ? '<span class=\"chip ok\">summarised</span>'"
    " : '<span class=\"chip\">live</span>'",
    "it.size_bytes != null ? escapeHtml(it.size_bytes) : ''",
    "editable ? '' : 'disabled'",
    "editable && !it.discovered ? '' : 'disabled'",
}
ESCAPE_HTML_BODY = [
    "function escapeHtml(s) {",
    "return String(s == null ? '' : s)",
    ".replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')",
    ".replace(/\"/g, '&quot;').replace(/'/g, '&#39;');",
    "}",
]
ESCAPE_REPLACEMENTS = [
    ("&", "&amp;"),
    ("<", "&lt;"),
    (">", "&gt;"),
    ('"', "&quot;"),
    ("'", "&#39;"),
]


def test_tier_switch_sends_corpus_only_when_checked(webui_source: str) -> None:
    """The semantic New form adds ``tier: corpus`` only when the switch is on."""
    script = _script_lines(webui_source)
    assert script.count(BODY_TIER_LINE) == 1, "tier must be sent on one guarded line"
    assert [line for line in script if "body.tier" in line] == [BODY_TIER_LINE]
    checkbox = _input(webui_source, "memFormTierCorpus")
    assert checkbox.get("type") == "checkbox"
    form = " ".join(
        _function_lines(webui_source, "function memoryOpenForm(mode, key) {")
    )
    for reason in (
        "file layers refuse it",
        "An edit keeps the tier",
        "no corpus write scope",
    ):
        assert reason in form, f"the switch is disabled without saying why: {reason}"
    assert "$('memFormTierCorpus').disabled = tierNote !== '';" in form


def test_list_rows_carry_a_tier_chip(webui_source: str) -> None:
    """Each list row renders a tier chip; a row without a tier shows none."""
    rows = _function_lines(webui_source, "function renderList(items) {")
    assert any("tierChip(it.tier)" in line for line in rows), "no tier chip per row"
    chip = _function_lines(webui_source, "function tierChip(tier) {")
    assert "if (tier == null || tier === '') return '';" in chip
    assert any('class="chip warn">corpus' in line for line in chip)


def test_publish_buttons_call_the_index_route(webui_source: str) -> None:
    """Index (private) and Publish call ``/memory/index``; publish adds promote."""
    script = _script_lines(webui_source)
    assert "Index (private)" in webui_source
    assert "Publish to shared corpus" in webui_source
    body = _function_lines(webui_source, "async function indexUpload(id, publish) {")
    assert "let target = `/memory/index?file=${encodeURIComponent(item.key)}`;" in body
    assert body.count("if (publish) target += '&promote=corpus';") == 1
    assert "if (publish && res.tier !== 'corpus') {" in body, (
        "a publish the server did not confirm as corpus must not read as success"
    )
    assert any("console.error(err);" in line for line in body)
    code = [line for line in script if not line.startswith("//")]
    assert [line for line in code if "promote=corpus" in line] == [
        "if (publish) target += '&promote=corpus';"
    ]


def test_pdf_is_publishable_only_when_clean(webui_source: str) -> None:
    """A PDF reaches the index route at ``scanned_clean`` only; the hold is worded."""
    gate = " ".join(_function_lines(webui_source, "function indexableUpload(item) {"))
    assert "item.status === 'scanned_clean'" in gate
    assert "Boolean(item.key)" in gate
    assert "!item.busy" in gate
    hold = " ".join(_function_lines(webui_source, "function holdReason(item) {"))
    assert "'scan pending'" in hold


def test_hosted_defaults_follow_the_origin(webui_source: str) -> None:
    """Off localhost the page defaults to the page's own origin and the curator client."""
    script = _script_lines(webui_source)
    assert "const HOSTED_CLIENT_ID = 'audittrace-curator';" in script
    assert (
        "const HOSTED = !['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);"
        in script
    )
    body = _function_lines(webui_source, "function applyHostedDefaults() {")
    assert sorted(line for line in body if ".value" in line) == HOSTED_LINES
    assert "if (!HOSTED) return;" in body
    assert script.count("applyHostedDefaults();") == 1
    scopes = next(line for line in script if "HOSTED_SCOPES" in line and "=" in line)
    assert "audittrace:query" not in " ".join(script[script.index(scopes) :][:6]), (
        "the curator client has no chat scope: asking for it is refused at login"
    )


def test_hosted_page_never_renders_the_raw_token(webui_source: str) -> None:
    """The token textarea is hidden and never filled when hosted."""
    body = _function_lines(webui_source, "function showToken(token) {")
    assert "$('accessTokenWrap').classList.toggle('hidden', HOSTED);" in body
    assert "if (!HOSTED) $('accessToken').value = token;" in body
    script = _script_lines(webui_source)
    assert [line for line in script if "$('accessToken')" in line] == [
        "if (!HOSTED) $('accessToken').value = token;"
    ], "the raw token may be written on one guarded line only"


def test_chat_tab_is_hidden_without_the_chat_scope(webui_source: str) -> None:
    """A token without ``audittrace:query`` loses the Chat tab and lands on Memory."""
    body = _function_lines(webui_source, "function showToken(token) {")
    assert "const canChat = jwtScopes().has('audittrace:query');" in body
    assert "$('tabChatBtn').classList.toggle('hidden', !canChat);" in body
    assert "if (!canChat) activateTab('memory');" in body


def _interpolations(body: str) -> list[str]:
    """The expression of every ``${...}`` in ``body`` (braces matched, nesting kept)."""
    found: list[str] = []
    at = 0
    while (start := body.find("${", at)) != -1:
        depth, end = 1, start + 2
        while depth:
            depth += (body[end] == "{") - (body[end] == "}")
            end += 1
        found.append(body[start + 2 : end - 1])
        at = end
    return found


def _escaped_or_closed(expr: str) -> bool:
    return expr.startswith(("escapeHtml(", "escapeAttr(")) or expr in (
        CLOSED_INTERPOLATIONS
    )


def test_escape_helper_replaces_the_five_html_characters(webui_source: str) -> None:
    """``escapeHtml`` really escapes (a no-op helper must redden), ``escapeAttr`` is it."""
    body = _function_lines(webui_source, "function escapeHtml(s) {")
    pairs = re.findall(r"\.replace\(/(.+?)/g, '([^']+)'\)", " ".join(body))
    assert pairs == ESCAPE_REPLACEMENTS, (
        f"escapeHtml does not apply the five replacements in order: {pairs}"
    )
    probe = "<img src=x onerror=\"a&b\" title='t'>"
    out = probe
    for old, new in pairs:
        out = out.replace(old, new)
    assert out == ("&lt;img src=x onerror=&quot;a&amp;b&quot; title=&#39;t&#39;&gt;"), (
        out
    )
    assert body == ESCAPE_HTML_BODY, f"escapeHtml body changed: {body}"
    assert (
        sum(
            bool(re.match(r"(?:const|let|var)?\s*escape(?:Html|Attr)\s*=[^=]", line))
            for line in _script_lines(webui_source)
        )
        == 0
    ), "escapeHtml or escapeAttr is reassigned"
    assert "function escapeAttr(s) { return escapeHtml(s); }" in _script_lines(
        webui_source
    )


def test_every_row_interpolation_is_escaped_or_closed(webui_source: str) -> None:
    """Each ``${...}`` in a row, chip or cell builder is escaped or a closed expression."""
    for header in (
        "function renderList(items) {",
        "function renderUploadList() {",
        "function renderScanChip(status) {",
        "function renderResultChip(result) {",
    ):
        body = "\n".join(_function_lines(webui_source, header))
        expressions = _interpolations(body)
        assert len(expressions) >= 2, f"{header}: the pin sees nothing"
        loose = [expr for expr in expressions if not _escaped_or_closed(expr)]
        assert loose == [], f"{header}: unescaped interpolation {loose}"


def test_chips_built_by_concatenation_escape_what_they_add(webui_source: str) -> None:
    """``tierChip`` and ``signatureChip`` add server text only through ``escapeHtml``."""
    for header, minimum in (
        ("function tierChip(tier) {", 1),
        ("function signatureChip(status) {", 2),
    ):
        body = " ".join(_function_lines(webui_source, header))
        operands = re.findall(r"'\s*\+\s*([^+;']+?)\s*\+\s*'", body)
        assert len(operands) >= minimum, f"{header}: the pin sees nothing"
        assert all(op.startswith("escapeHtml(") for op in operands), (
            f"{header}: unescaped concatenation {operands}"
        )


def test_every_refusal_shows_the_server_detail(webui_source: str) -> None:
    """A refusal reaches the curator as the server's own ``detail`` text, never a fixed one."""
    script = _script_lines(webui_source)
    mem_api = _function_lines(
        webui_source, "async function memApi(method, path, body) {"
    )
    assert (
        "const msg = (data && (data.detail || data.error?.message)) || "
        "`HTTP ${r.status}`;"
    ) in mem_api
    assert "throw new Error(msg);" in mem_api
    index_upload = _function_lines(
        webui_source, "async function indexUpload(id, publish) {"
    )
    assert "item.result = { ok: false, text: err.message };" in index_upload
    upload = _function_lines(webui_source, "async function uploadDocument() {")
    assert (
        "const detail = (body && (body.detail || JSON.stringify(body))) || "
        "`HTTP ${r.status}`;"
    ) in upload
    assert "setUploadMessage(`Upload refused (HTTP ${r.status}): ${detail}`);" in upload
    assert script.count("throw new Error(msg);") == 1


def test_busy_row_blocks_a_second_request(webui_source: str) -> None:
    """The in-flight flag is set before the request and blocks publishing again."""
    index_upload = _function_lines(
        webui_source, "async function indexUpload(id, publish) {"
    )
    assert index_upload.index("item.busy = true;") < index_upload.index(
        "const res = await memApi('POST', target);"
    )
    assert "item.busy = false;" in index_upload
    assert any(
        line.startswith("return Boolean(item.key) && !item.busy")
        for line in _function_lines(webui_source, "function indexableUpload(item) {")
    )


def test_page_has_no_inline_event_handlers(webui_source: str) -> None:
    """No ``on...=`` attribute anywhere: a hash-only CSP would block it."""
    assert re.findall(r"[\s\"']on[a-z]+\s*=", webui_source) == []


def test_raw_token_never_reaches_the_visible_log(webui_source: str) -> None:
    """No ``log(...)`` call names the token value or its storage key."""
    calls = [
        line
        for line in _script_lines(webui_source)
        if line.startswith("log(") or " log(" in line
    ]
    assert len(calls) >= 10, "the pin sees too few log calls"
    holders = ("access_token", "accessToken", "${token}", "SS_get(")
    leaking = [
        line
        for line in calls
        if any(h in line[line.index("log(") :] for h in holders)
        and "oidc_state" not in line
    ]
    assert leaking == [], f"a log call may carry the token: {leaking}"
    for line in calls:
        args = re.sub(r"'[^']*'", "", line[line.index("log(") :])
        args = re.sub(
            r"`([^`]*)`",
            lambda m: " ".join(re.findall(r"\$\{(.*?)\}", m.group(1))),
            args,
        )
        assert not re.search(r"\btoken\b", args), f"token passed to log: {line}"


def test_storage_keys_stay_the_login_keys(webui_source: str) -> None:
    """Nothing diagnostic is persisted: the stored key set is the login one (W1)."""
    script = _script_lines(webui_source)
    keys = {
        match for line in script for match in re.findall(r"SS_set\('([a-z_]+)'", line)
    }
    assert keys == SS_KEYS, f"stored keys changed: {sorted(keys)}"
    storage = [
        line
        for line in script
        if not line.startswith("//") and re.search(r"localStorage|sessionStorage", line)
    ]
    assert storage == STORAGE_LINES, (
        f"storage is touched outside the SS helpers: {storage}"
    )
    assert not any("document.cookie" in line for line in script)


def test_caught_errors_reach_the_console(webui_source: str) -> None:
    """A caught server or network error is logged with ``console.error`` (A1-R8)."""
    for header in (
        "async function uploadDocument() {",
        "async function pollScanStatus(id) {",
        "async function indexUpload(id, publish) {",
        "async function memoryRefresh() {",
    ):
        body = _function_lines(webui_source, header)
        assert any(
            re.fullmatch(r"console\.error\((?:e|err)\);", line) for line in body
        ), f"{header}: a caught error is not sent to console.error"


def test_readme_documents_the_removal_runbook() -> None:
    """The README carries the runbook for removing a wrongly published document."""
    text = " ".join(WEBUI_README.read_text(encoding="utf-8").split())
    assert "## Removing a wrongly published document" in text
    assert "DELETE /memory/semantic/{collection}/{document_id}" in text
    assert "audittrace:audit" in text


def test_readme_trust_model_describes_both_modes_and_the_real_storage() -> None:
    """The trust model names hosted mode and ``localStorage``, not a stale local-only claim."""
    text = " ".join(WEBUI_README.read_text(encoding="utf-8").split())
    section = text[text.index("## Trust model + scope") :]
    section = section[: section.index("## Configuration")]
    assert "Hosted" in section and "audittrace-curator" in section
    assert "Storage: `localStorage`, not `sessionStorage`" in section
    assert "Localhost-only" not in section
    assert "No persistence beyond sessionStorage" not in section
