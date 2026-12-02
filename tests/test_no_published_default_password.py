"""No shipped file publishes a default user password.

A fresh install reachable from the internet must not carry a known credential,
so the Helm chart, the Compose realm import and the helper script all ship none:
the first password is set in the Keycloak admin console, or (script) supplied
explicitly by the operator.

* repo-wide: the historical default string appears in no tracked file except the
  explicit, minimal ``HISTORY_EXCLUDED`` list (an ADR that quotes it as history);
* the Compose realm import seeds the user without a ``credentials`` block;
* ``scripts/setup-human-user.sh`` refuses to run without an explicit temporary
  password (env or prompt), never prints it back, and never defaults it.

Falsifiability: the ``neuter`` tests re-create each removed default in a copy
and show the guard turns red. Mocks: none (``curl`` is a PATH shim that records
whether the script reached the network).
"""

from __future__ import annotations

import json
import os
import pty
import shutil
import subprocess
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


def _tracked_text_files() -> dict[str, str]:
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    files: dict[str, str] = {}
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode()
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        try:
            files[rel] = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary payloads cannot carry the plain-text default
    return files


class TestRepoWide:
    def test_the_scan_is_not_vacuous(self) -> None:
        files = _tracked_text_files()
        assert len(files) > 500, "the scan must cover the tracked tree"
        for must in (
            "scripts/setup-human-user.sh",
            "keycloak/realm-audittrace.json",
            "charts/audittrace/files/realm-audittrace.json",
            "charts/audittrace/values.yaml",
        ):
            assert must in files

    def test_published_default_appears_in_no_shipped_file(self) -> None:
        hits = sorted(
            rel
            for rel, text in _tracked_text_files().items()
            if PUBLISHED in text and rel not in HISTORY_EXCLUDED
        )
        assert hits == []

    def test_every_exclusion_is_still_needed(self) -> None:
        files = _tracked_text_files()
        for rel in HISTORY_EXCLUDED:
            assert PUBLISHED in files[rel], f"stale exclusion: {rel}"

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


def _shim_env(tmp_path: Path, **extra: str) -> tuple[dict[str, str], Path]:
    """PATH shim for ``curl``: records that it was called, then fails."""
    shim = tmp_path / "shim"
    shim.mkdir()
    marker = tmp_path / "curl-called"
    curl = shim / "curl"
    curl.write_text(f'#!/bin/sh\necho called >> "{marker}"\nexit 22\n')
    curl.chmod(0o755)
    env = hermetic_env(KEYCLOAK_ADMIN_PASSWORD="admin-for-test", **extra)
    # The suite's sentinel shim dir must stay FIRST on PATH (hermetic guard).
    first, *rest = env["PATH"].split(os.pathsep)
    env["PATH"] = os.pathsep.join([first, str(shim), *rest])
    env.pop("AUDITTRACE_HUMAN_TEMP_PASSWORD", None)
    env.update(extra)
    return env, marker


def _run_script(env: dict[str, str], script: Path = SCRIPT):
    return subprocess.run(
        ["bash", str(script)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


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

    def test_an_empty_value_is_refused_like_an_unset_one(self, tmp_path: Path) -> None:
        env, marker = _shim_env(tmp_path, AUDITTRACE_HUMAN_TEMP_PASSWORD="")
        result = _run_script(env)
        assert result.returncode == 2 and not marker.exists()

    def test_an_explicit_value_passes_the_gate_and_reaches_the_network(
        self, tmp_path: Path
    ) -> None:
        env, marker = _shim_env(tmp_path, AUDITTRACE_HUMAN_TEMP_PASSWORD=OPERATOR_VALUE)
        result = _run_script(env)
        assert marker.exists(), "an explicit value must get past the gate"
        assert "AUDITTRACE_HUMAN_TEMP_PASSWORD" not in result.stderr
        assert OPERATOR_VALUE not in result.stdout + result.stderr

    def test_the_value_is_prompted_for_on_a_terminal(self, tmp_path: Path) -> None:
        env, marker = _shim_env(tmp_path)
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                ["bash", str(SCRIPT)],
                env=env,
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            os.write(master, (OPERATOR_VALUE + "\n").encode())
            out, err = proc.communicate(timeout=60)
        finally:
            os.close(master)
            os.close(slave)
        assert marker.exists(), "a prompted value must get past the gate"
        assert OPERATOR_VALUE not in out + err, "the prompt must not echo the value"

    def test_the_script_never_prints_the_password_back(self) -> None:
        text = SCRIPT.read_text()
        assert "Temp pw:" not in text
        assert "$TEMP_PASSWORD" not in text.split("cat <<EOF", 1)[1]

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
