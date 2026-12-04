"""No shipped file publishes a default user password.

A fresh install reachable from the internet must not carry a known credential,
so the Helm chart, the Compose realm import and the helper script all ship none:
the first password is set in the Keycloak admin console, or (script) supplied
explicitly by the operator.

* repo-wide: the historical default string appears in no tracked file except the
  explicit, minimal ``HISTORY_EXCLUDED`` list (an ADR that quotes it as history);
* the Compose realm import seeds the user without a ``credentials`` block;
* ``scripts/setup-human-user.sh`` refuses to run without an explicit temporary
  password (env or prompt) and without an explicit user identity (username,
  e-mail, first and last name: no personal default is shipped), never prints
  the password back on ANY of the four client x user paths, and never defaults it.

Falsifiability: the ``neuter`` tests re-create each removed default in a copy
and show the guard turns red. Mocks: none (``curl`` is a PATH shim that records
whether the script reached the network).
"""

from __future__ import annotations

import contextlib
import json
import os
import pty
import re
import select
import shutil
import subprocess
import termios
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._hermetic_env import hermetic_env

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "setup-human-user.sh"
COMPOSE_REALM = REPO_ROOT / "keycloak" / "realm-audittrace.json"

# Assembled so this file does not itself contain the string it forbids.
PUBLISHED = "change-me-" + "on-first-login"

#: Tracked files allowed to quote PUBLISHED. Keep this list minimal: every entry
#: must still contain the string (asserted below), so a stale entry fails.
HISTORY_EXCLUDED = frozenset({"docs/ADR-032-oauth2-device-flow.md"})

OPERATOR_VALUE = "op-supplied-Zx81-pw"


def _tracked_files() -> dict[str, bytes]:
    """Every tracked regular file as raw bytes (no decoding, so a file with a
    stray non-UTF-8 byte cannot slip past the scan)."""
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    files: dict[str, bytes] = {}
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode()
        path = REPO_ROOT / rel
        if path.is_file():
            files[rel] = path.read_bytes()
    return files


def _published_hits(files: dict[str, bytes]) -> list[str]:
    needle = PUBLISHED.encode()
    return sorted(
        rel
        for rel, raw in files.items()
        if needle in raw and rel not in HISTORY_EXCLUDED
    )


class TestRepoWide:
    def test_the_scan_is_not_vacuous(self) -> None:
        files = _tracked_files()
        assert len(files) > 500, "the scan must cover the tracked tree"
        for must in (
            "scripts/setup-human-user.sh",
            "keycloak/realm-audittrace.json",
            "charts/audittrace/files/realm-audittrace.json",
            "charts/audittrace/values.yaml",
        ):
            assert must in files

    def test_published_default_appears_in_no_shipped_file(self) -> None:
        assert _published_hits(_tracked_files()) == []

    def test_neuter_a_file_with_a_non_utf8_byte_is_still_scanned(self) -> None:
        """Neuter: a text file carrying the string plus one non-UTF-8 byte."""
        files = {"scripts/x.sh": b"echo " + PUBLISHED.encode() + b"\n\xff\n"}
        assert _published_hits(files) == ["scripts/x.sh"]

    def test_every_exclusion_is_still_needed(self) -> None:
        files = _tracked_files()
        for rel in HISTORY_EXCLUDED:
            assert PUBLISHED.encode() in files[rel], f"stale exclusion: {rel}"

    def test_the_chart_has_no_seeded_user_password_value(self) -> None:
        values = (REPO_ROOT / "charts/audittrace/values.yaml").read_text()
        realm = (
            REPO_ROOT / "charts/audittrace/files/realm-audittrace.json"
        ).read_text()
        assert "temporaryPassword" not in values + realm
        assert "seededUser" not in values + realm


class TestComposeRealm:
    def test_no_user_carries_a_credentials_block(self) -> None:
        users = json.loads(COMPOSE_REALM.read_text())["users"]
        assert users, "positive control: the realm seeds at least one user"
        assert [u["username"] for u in users if "credentials" in u] == []

    def test_neuter_a_restored_block_is_detected(self, tmp_path: Path) -> None:
        realm = json.loads(COMPOSE_REALM.read_text())
        realm["users"][0]["credentials"] = [
            {"type": "password", "value": PUBLISHED, "temporary": True}
        ]
        f = tmp_path / "realm.json"
        f.write_text(json.dumps(realm))
        users = json.loads(f.read_text())["users"]
        assert [u for u in users if "credentials" in u], "the guard would be red"


_CURL_SHIM = """#!/bin/sh
# Test double for curl: answers the Keycloak admin calls the script makes, so
# the script can run to completion on every path; records that the network was
# reached, which resources were created and the body of the create-user request
# (user-body). CLIENT_EXISTS / USER_EXISTS (=1)
# say whether the realm already holds the client / the user.
echo called >> "$SHIM_DIR/curl-called"
case "$*" in
  *openid-connect/token*) echo '{"access_token":"tok"}' ;;
  *"-X POST"*"/protocol-mappers/models") echo mapper >> "$SHIM_DIR/calls" ;;
  *"-X POST"*"/clients")
    echo client >> "$SHIM_DIR/calls"; touch "$SHIM_DIR/client-created" ;;
  *"clients?clientId="*)
    if [ "$CLIENT_EXISTS" = 1 ] || [ -e "$SHIM_DIR/client-created" ]; then
      echo '[{"id":"client-uuid"}]'
    else echo '[]'; fi ;;
  *"-X POST"*"/users")
    prev=""
    for a in "$@"; do
      # the request body carries the password: the script sends it on STDIN
      # (--data-binary @-), never as a -d argument
      if [ "$prev" = "--data-binary" ] && [ "$a" = "@-" ]; then
        cat > "$SHIM_DIR/user-body"
      fi
      if [ "$prev" = "-d" ]; then printf '%s' "$a" > "$SHIM_DIR/user-argv-body"; fi
      prev="$a"
    done
    echo user >> "$SHIM_DIR/calls"; touch "$SHIM_DIR/user-created" ;;
  *"users?username="*)
    if [ "$USER_EXISTS" = 1 ] || [ -e "$SHIM_DIR/user-created" ]; then
      echo '[{"id":"user-uuid"}]'
    else echo '[]'; fi ;;
esac
exit 0
"""

#: A generic, obviously fictional identity: the script ships none of its own.
IDENTITY = {
    "AUDITTRACE_HUMAN_USER": "test-user",
    "AUDITTRACE_HUMAN_EMAIL": "test-user@example.invalid",
    "AUDITTRACE_HUMAN_FIRST_NAME": "Test",
    "AUDITTRACE_HUMAN_LAST_NAME": "User",
}

#: Every (client already exists, user already exists) combination.
PATHS = [(c, u) for c in (True, False) for u in (True, False)]
PATH_IDS = [
    f"client-{'exists' if c else 'missing'}-user-{'exists' if u else 'missing'}"
    for c, u in PATHS
]


def _shim_env(
    tmp_path: Path,
    shim_body: str = _CURL_SHIM,
    client_exists: bool = True,
    user_exists: bool = False,
    **extra: str | None,
) -> tuple[dict[str, str], Path]:
    """Env whose first ``curl`` on PATH is a recording shim (A-r2-4).

    Under the suite's hermetic guard the sentinel dir must stay FIRST on PATH
    (it holds only ``kubectl``/``helm``, so it cannot shadow ``curl``). The shim
    dir goes right behind it, ahead of every other PATH entry, so a real
    ``curl`` can never win, with or without the sentinel dir.
    """
    shim = tmp_path / "shim"
    shim.mkdir()
    marker = shim / "curl-called"
    curl = shim / "curl"
    curl.write_text(shim_body)
    curl.chmod(0o755)
    env = hermetic_env(KEYCLOAK_ADMIN_PASSWORD="admin-for-test", **extra)
    # What hermetic_env prepends (the sentinel dir, or nothing) for a probe PATH.
    sentinel = hermetic_env(base={"PATH": "/probe"})["PATH"].split(os.pathsep)[:-1]
    rest = [p for p in env["PATH"].split(os.pathsep) if p not in sentinel]
    env["PATH"] = os.pathsep.join([*sentinel, str(shim), *rest])
    env["SHIM_DIR"] = str(shim)
    env.pop("AUDITTRACE_HUMAN_TEMP_PASSWORD", None)
    env.update(IDENTITY)
    env["CLIENT_EXISTS"] = "1" if client_exists else "0"
    env["USER_EXISTS"] = "1" if user_exists else "0"
    for key, value in extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env, marker


def _calls(marker: Path) -> list[str]:
    """Resources the script created through the shim, in order."""
    calls = marker.parent / "calls"
    return calls.read_text().split() if calls.exists() else []


def _path_dir(tmp_path: Path, client_exists: bool, user_exists: bool) -> Path:
    base = tmp_path / f"c{int(client_exists)}u{int(user_exists)}"
    base.mkdir()
    return base


def _exposed_paths(script: Path, tmp_path: Path) -> list[tuple[bool, bool]]:
    """Paths on which the supplied value shows in stdout or stderr."""
    exposed = []
    for client_exists, user_exists in PATHS:
        env, _ = _shim_env(
            _path_dir(tmp_path, client_exists, user_exists),
            client_exists=client_exists,
            user_exists=user_exists,
            AUDITTRACE_HUMAN_TEMP_PASSWORD=OPERATOR_VALUE,
        )
        result = _run_script(env, script)
        if OPERATOR_VALUE in result.stdout + result.stderr:
            exposed.append((client_exists, user_exists))
    return exposed


def _assert_created_user_is_the_supplied_one(marker: Path) -> None:
    """The create-user request the script sent carries the SUPPLIED identity
    and password (positive control: the body was recorded at all)."""
    body = json.loads((marker.parent / "user-body").read_text())
    assert body["username"] == IDENTITY["AUDITTRACE_HUMAN_USER"]
    assert body["email"] == IDENTITY["AUDITTRACE_HUMAN_EMAIL"]
    assert body["firstName"] == IDENTITY["AUDITTRACE_HUMAN_FIRST_NAME"]
    assert body["lastName"] == IDENTITY["AUDITTRACE_HUMAN_LAST_NAME"]
    assert body["credentials"][0]["value"] == OPERATOR_VALUE
    assert body["credentials"][0]["temporary"] is True


def _run_script(env: dict[str, str], script: Path = SCRIPT):
    return subprocess.run(
        ["bash", str(script)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


@contextlib.contextmanager
def _terminal() -> Iterator[tuple[int, int]]:
    master, slave = pty.openpty()
    try:
        yield master, slave
    finally:
        os.close(master)
        os.close(slave)


def _read_until(master: int, needle: bytes, proc: subprocess.Popen[str]) -> bytes:
    """Read the pty master until ``needle`` appears or the child exits."""
    seen = b""
    while needle not in seen:
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
        elif proc.poll() is not None:
            break
    return seen


def _drain(master: int) -> bytes:
    seen = b""
    while select.select([master], [], [], 0.2)[0]:
        try:
            chunk = os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
    return seen


def _type_value_at_prompt(
    script: Path, env: dict[str, str], value: str
) -> tuple[int, str, bytes]:
    """Run ``script`` on a pty, type ``value`` at its prompt, return
    (returncode, stdout, everything the terminal showed).

    stderr is the terminal, so the prompt and any echo are both visible on the
    master. The value is typed only once the terminal's ECHO flag is off (or
    after a bounded wait, which is what a script that never turns echo off
    gets), so a no-echo prompt is not confused with a race.
    """
    with _terminal() as (master, slave):
        proc = subprocess.Popen(
            ["bash", str(script)],
            env=env,
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=slave,
            text=True,
        )
        shown = _read_until(master, b"not echoed", proc)
        for _ in range(50):
            if not termios.tcgetattr(slave)[3] & termios.ECHO:
                break
            select.select([], [], [], 0.02)
        os.write(master, (value + "\n").encode())
        out, _ = proc.communicate(timeout=60)
        shown += _drain(master)
    return proc.returncode, out, shown


#: Names that carry the password: the shell variable, the env name it is read
#: from, and the request body that embeds it (built through jq's environment).
_PASSWORD_CARRIERS = frozenset(
    {"TEMP_PASSWORD", "AUDITTRACE_HUMAN_TEMP_PASSWORD", "USER_PAYLOAD"}
)

_ASSIGNMENT = re.compile(r"\s*(?:export\s+|local\s+)?([A-Za-z_][A-Za-z0-9_]*)\+?=")


def _names_re(names: frozenset[str]) -> re.Pattern[str]:
    alt = "|".join(sorted(map(re.escape, names), key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{alt})(?![A-Za-z0-9_])")


def _carrier_names(text: str) -> frozenset[str]:
    """The password carriers plus every variable assigned (transitively) from
    one of them on a single line, e.g. ``_p="$USER_PAYLOAD"``."""
    names = set(_PASSWORD_CARRIERS)
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    changed = True
    while changed:
        changed = False
        pattern = _names_re(frozenset(names))
        for line in code:
            m = _ASSIGNMENT.match(line)
            if m and m.group(1) not in names and pattern.search(line):
                names.add(m.group(1))
                changed = True
    return frozenset(names)


def _password_lines(text: str) -> list[str]:
    """Stripped non-comment lines naming the password by ANY carrier: the
    variable ``TEMP_PASSWORD``, its env name, the request body
    ``USER_PAYLOAD`` and any variable assigned from one of them (computed to a
    fixpoint, single-line assignments)."""
    pattern = _names_re(_carrier_names(text))
    return [
        line.strip()
        for line in text.splitlines()
        if pattern.search(line) and not line.lstrip().startswith("#")
    ]


#: The ONLY places the script may name the password (either name).
_ALLOWED_REFERENCES = (
    r'TEMP_PASSWORD="\$\{AUDITTRACE_HUMAN_TEMP_PASSWORD:-\}"',  # assignment
    r'if \[\[ -z "\$\{TEMP_PASSWORD//\[\[:space:\]\]/\}" \]\]; then',  # gate
    r'read -r -s -p ".*" TEMP_PASSWORD',  # silent prompt
    r'if \[\[ -z "\$\{TEMP_PASSWORD//\[\[:space:\]\]/\}" \]\]; then',  # re-gate
    r'echo "error: AUDITTRACE_HUMAN_TEMP_PASSWORD not set" >&2',  # message, no value
    # the body is built from the password (through jq's environment), once ...
    r'USER_PAYLOAD="\$\(TEMP_PW="\$TEMP_PASSWORD" jq -n \\',
    # ... and sent once, on stdin (never as an argument)
    r'printf \'%s\' "\$USER_PAYLOAD" \| curl_admin -s -S --fail -X POST \\',
)


def _identity_defaults(text: str) -> list[str]:
    """Defaults or literals that would ship a person's name or address."""
    return [
        *re.findall(r"AUDITTRACE_HUMAN_[A-Z_]+:-[^}]", text),
        *re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text),
        *re.findall(r'(?:firstName|lastName): "', text),
    ]


@pytest.mark.skipif(shutil.which("jq") is None, reason="script requires jq")
class TestSetupHumanUserScript:
    def test_refuses_without_an_explicit_password_and_touches_no_network(
        self, tmp_path: Path
    ) -> None:
        env, marker = _shim_env(tmp_path)
        result = _run_script(env)
        assert result.returncode == 2
        assert "AUDITTRACE_HUMAN_TEMP_PASSWORD" in result.stderr
        assert not marker.exists(), "refusal must come before any network call"

    @pytest.mark.parametrize("blank", ["", "   ", "\t", " \t "])
    def test_an_empty_or_blank_value_is_refused_like_an_unset_one(
        self, tmp_path: Path, blank: str
    ) -> None:
        env, marker = _shim_env(tmp_path, AUDITTRACE_HUMAN_TEMP_PASSWORD=blank)
        result = _run_script(env)
        assert result.returncode == 2 and not marker.exists()

    def test_neuter_a_blank_value_check_removed_is_detected(
        self, tmp_path: Path
    ) -> None:
        """Neuter: the gate tests only for the empty string -> blank passes."""
        neutered = tmp_path / "setup-human-user.sh"
        neutered.write_text(
            SCRIPT.read_text().replace(
                "${TEMP_PASSWORD//[[:space:]]/}", "$TEMP_PASSWORD"
            )
        )
        env, marker = _shim_env(tmp_path, AUDITTRACE_HUMAN_TEMP_PASSWORD="   ")
        result = _run_script(env, neutered)
        assert marker.exists() and result.returncode != 2, "the guard would be red"

    def test_the_shim_wins_over_any_real_curl_on_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = tmp_path / "real"
        real.mkdir()
        (real / "curl").write_text("#!/bin/sh\nexit 99\n")
        (real / "curl").chmod(0o755)
        # A real curl placed FIRST by the caller's own PATH.
        monkeypatch.setenv("PATH", os.pathsep.join([str(real), os.environ["PATH"]]))
        env, _ = _shim_env(tmp_path)
        assert shutil.which("curl", path=env["PATH"]) == str(tmp_path / "shim" / "curl")

    @pytest.mark.parametrize(("client_exists", "user_exists"), PATHS, ids=PATH_IDS)
    def test_an_explicit_value_runs_every_path_and_is_never_shown(
        self, tmp_path: Path, client_exists: bool, user_exists: bool
    ) -> None:
        env, marker = _shim_env(
            tmp_path,
            client_exists=client_exists,
            user_exists=user_exists,
            AUDITTRACE_HUMAN_TEMP_PASSWORD=OPERATOR_VALUE,
        )
        result = _run_script(env)
        assert result.returncode == 0, result.stderr
        assert marker.exists(), "an explicit value must get past the gate"
        assert "Keycloak ready" in result.stdout, "ran to the end"
        # Positive control: the branch under test really ran.
        expected = ([] if client_exists else ["client", "mapper"]) + (
            [] if user_exists else ["user"]
        )
        assert _calls(marker) == expected
        assert OPERATOR_VALUE not in result.stdout + result.stderr
        if not user_exists:
            _assert_created_user_is_the_supplied_one(marker)
            # the password is on stdin only: no `-d <body>` argument was seen
            assert not (marker.parent / "user-argv-body").exists()
        else:
            assert not (marker.parent / "user-body").exists()

    @pytest.mark.parametrize(("client_exists", "user_exists"), PATHS, ids=PATH_IDS)
    def test_the_value_is_prompted_for_on_a_terminal_without_echo(
        self, tmp_path: Path, client_exists: bool, user_exists: bool
    ) -> None:
        env, marker = _shim_env(
            tmp_path, client_exists=client_exists, user_exists=user_exists
        )
        rc, out, shown = _type_value_at_prompt(SCRIPT, env, OPERATOR_VALUE)
        assert rc == 0, shown
        assert marker.exists(), "a prompted value must get past the gate"
        assert b"not echoed" in shown, "positive control: the prompt was shown"
        assert b"Keycloak ready" in shown or "Keycloak ready" in out
        assert OPERATOR_VALUE.encode() not in shown, "the terminal must not echo it"
        assert OPERATOR_VALUE not in out

    @pytest.mark.parametrize(
        "missing",
        sorted(IDENTITY),
        ids=[k.removeprefix("AUDITTRACE_HUMAN_") for k in sorted(IDENTITY)],
    )
    @pytest.mark.parametrize("blank", [None, "", "  "])
    def test_a_missing_or_blank_identity_is_refused_before_any_network_call(
        self, tmp_path: Path, missing: str, blank: str | None
    ) -> None:
        env, marker = _shim_env(
            tmp_path,
            AUDITTRACE_HUMAN_TEMP_PASSWORD=OPERATOR_VALUE,
            **{missing: blank},
        )
        result = _run_script(env)
        assert result.returncode == 2, result.stderr
        assert missing in result.stderr
        assert not marker.exists(), "refusal must come before any network call"

    def test_the_script_carries_no_default_for_the_identity(self) -> None:
        assert _identity_defaults(SCRIPT.read_text()) == []

    @pytest.mark.parametrize(
        "edit",
        [
            *[
                (f'="${{{name}:-}}"', f'="${{{name}:-someone}}"')
                for name in sorted(IDENTITY)
            ],
            ("firstName: $first,", 'firstName: "Someone",'),
            ("lastName: $last,", 'lastName: "Else",'),
            ('--arg email "$USER_EMAIL"', '--arg email "someone@example.test"'),
        ],
        ids=lambda e: e[1][:40] if isinstance(e, tuple) else None,
    )
    def test_neuter_a_restored_identity_default_is_detected(
        self, edit: tuple[str, str]
    ) -> None:
        """Neuter: a default or a hard-coded name/address returns -> red."""
        text = SCRIPT.read_text()
        assert edit[0] in text
        assert _identity_defaults(text.replace(*edit)) != []

    def test_the_password_is_referenced_only_at_its_known_sites(self) -> None:
        lines = _password_lines(SCRIPT.read_text())
        assert len(lines) == len(_ALLOWED_REFERENCES), lines
        for line, pattern in zip(lines, _ALLOWED_REFERENCES, strict=True):
            assert re.fullmatch(pattern, line), line
        assert "Temp pw:" not in SCRIPT.read_text()

    def test_neuter_a_log_line_printing_the_password_is_detected(
        self, tmp_path: Path
    ) -> None:
        """Neuter: a log line after the first curl -> both checks go red."""
        neutered = tmp_path / "setup-human-user.sh"
        text = SCRIPT.read_text()
        anchor = '  log "user id: $USER_ID"\n'
        assert anchor in text
        neutered.write_text(
            text.replace(anchor, anchor + '  log "temp password: $TEMP_PASSWORD"\n')
        )
        assert _exposed_paths(neutered, tmp_path), "runtime check would be red"
        assert len(_password_lines(neutered.read_text())) != len(_ALLOWED_REFERENCES), (
            "static check would be red"
        )

    def test_neuter_a_hard_coded_identity_after_the_loop_is_detected(
        self, tmp_path: Path
    ) -> None:
        """Neuter: a literal assigned after the identity loop overrides the
        supplied value; the recorded create-user body no longer matches."""
        neutered = tmp_path / "setup-human-user.sh"
        text = SCRIPT.read_text()
        anchor = "    exit 2\n  fi\ndone\n"
        assert text.count(anchor) == 1
        neutered.write_text(text.replace(anchor, anchor + 'USER_LAST_NAME="Someone"\n'))
        env, marker = _shim_env(
            tmp_path,
            user_exists=False,
            AUDITTRACE_HUMAN_TEMP_PASSWORD=OPERATOR_VALUE,
        )
        assert _run_script(env, neutered).returncode == 0
        with pytest.raises(AssertionError):
            _assert_created_user_is_the_supplied_one(marker)

    def test_neuter_a_prompt_that_echoes_is_detected(self, tmp_path: Path) -> None:
        """Neuter: ``read -r -s`` -> ``read -r`` (echo on) -> terminal shows it."""
        neutered = tmp_path / "setup-human-user.sh"
        text = SCRIPT.read_text()
        assert "read -r -s -p" in text
        neutered.write_text(text.replace("read -r -s -p", "read -r -p"))
        env, _ = _shim_env(tmp_path)
        _, _, shown = _type_value_at_prompt(neutered, env, OPERATOR_VALUE)
        assert OPERATOR_VALUE.encode() in shown, "the guard would be red"

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param(
                'if [[ "${AT_DEBUG:-0}" == 1 ]]; then log "payload $USER_PAYLOAD"; fi\n',
                id="env-gated-debug-print-of-the-request-body",
            ),
            pytest.param(
                '_p="$USER_PAYLOAD"\nif [[ -n "${AT_DEBUG:-}" ]]; then echo "$_p"; fi\n',
                id="alias-of-the-request-body-printed",
            ),
            pytest.param(
                '_q="$TEMP_PASSWORD"\n_r="$_q"\nif [[ -n "${AT_DEBUG:-}" ]]; then echo "$_r"; fi\n',
                id="alias-of-the-alias-of-the-password-printed",
            ),
        ],
    )
    def test_neuter_a_print_of_a_derived_carrier_on_no_normal_path_is_detected(
        self, extra: str
    ) -> None:
        """Neuter: a print, gated on a variable no normal path sets, of the
        body that embeds the password (or an alias of it). No run reaches it;
        the static check counts the carriers, so it goes red."""
        text = SCRIPT.read_text()
        anchor = '  log "user id: $USER_ID"\n'
        assert anchor in text
        neutered = text.replace(anchor, anchor + extra)
        assert len(_password_lines(neutered)) != len(_ALLOWED_REFERENCES)

    def test_the_real_script_has_exactly_the_pinned_carrier_set(self) -> None:
        assert _carrier_names(SCRIPT.read_text()) == _PASSWORD_CARRIERS

    @pytest.mark.parametrize(
        ("anchor", "line", "paths"),
        [
            pytest.param(
                "  log \"creating client '$CLIENT_ID'\"\n",
                '  log "pw $AUDITTRACE_HUMAN_TEMP_PASSWORD"\n',
                [(False, True), (False, False)],
                id="env-name-in-the-client-create-branch",
            ),
            pytest.param(
                "  log \"user '$USERNAME' already exists (id=$USER_ID) — skipping creation\"\n",
                '  log "pw $AUDITTRACE_HUMAN_TEMP_PASSWORD"\n',
                [(True, True), (False, True)],
                id="env-name-in-the-user-exists-branch",
            ),
            pytest.param(
                "  log \"creating client '$CLIENT_ID'\"\n",
                '  log "pw $TEMP_PASSWORD"\n',
                [(False, True), (False, False)],
                id="variable-in-the-client-create-branch",
            ),
        ],
    )
    def test_neuter_a_print_on_a_path_the_old_check_never_ran_is_detected(
        self, tmp_path: Path, anchor: str, line: str, paths: list[tuple[bool, bool]]
    ) -> None:
        """Neuter: the value printed (by its env name or the variable) in a
        branch that ran only for a client-missing / user-exists realm. The old
        single path (client exists, user missing) never reached either; the
        four-path run and the two-name static check both go red."""
        neutered = tmp_path / "setup-human-user.sh"
        text = SCRIPT.read_text()
        assert anchor in text
        neutered.write_text(text.replace(anchor, anchor + line, 1))
        exposed = _exposed_paths(neutered, tmp_path)
        assert sorted(exposed) == sorted(paths)
        assert (True, False) not in exposed, "the old single path was blind to it"
        assert len(_password_lines(neutered.read_text())) != len(_ALLOWED_REFERENCES)

    def test_neuter_a_default_is_detected(self, tmp_path: Path) -> None:
        """Neuter: restore ``:-<default>`` -> the refusal test would be red."""
        neutered = tmp_path / "setup-human-user.sh"
        text = SCRIPT.read_text()
        anchor = 'TEMP_PASSWORD="${AUDITTRACE_HUMAN_TEMP_PASSWORD:-}"'
        assert anchor in text
        neutered.write_text(
            text.replace(
                anchor,
                f'TEMP_PASSWORD="${{AUDITTRACE_HUMAN_TEMP_PASSWORD:-{PUBLISHED}}}"',
            )
        )
        env, marker = _shim_env(tmp_path)
        _run_script(env, neutered)
        assert marker.exists(), "the neutered script runs without a value"
        assert PUBLISHED in neutered.read_text()
        assert PUBLISHED not in SCRIPT.read_text()
