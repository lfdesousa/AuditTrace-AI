"""No script under ``scripts/`` (nor the Makefile) names a secret on a command line.

The runtime tests (``test_no_secret_on_any_argv_scripts.py``,
``test_setup_vault_no_argv_secrets.py``) run the bootstrap and verify flows. This
scan covers the REST of the shipped shell, Python and Makefile text by SHAPE: a
secret-bearing variable expanded into an argv word is a defect whatever script it
sits in. Each shape has a neuter (a planted line) that must turn the scan RED, and
the scan itself fails when it covers fewer files than expected (a gate that ran on
zero items is a failure, not a pass).

Allowed forms are not exceptions to this scan: a secret reaches a command through
stdin, a config file descriptor (``curl -K <(...)``), the environment of one
command (``X=... cmd``, ``jq ... $ENV.X``, ``docker exec -e NAME``), or a
``--password-stdin``-style flag; none of them puts the value in an argument word.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

_SECRETISH = (
    r"[A-Za-z_]*(?:TOKEN|PASSWORD|PASSWD|SECRET|_PW|PW|BEARER|API_?KEY|PAT)[A-Za-z_]*"
)

#: shape name -> regex over ONE logical (backslash-joined) non-comment line.
SHAPES: dict[str, re.Pattern[str]] = {
    # kubectl/docker exec ... env "VAULT_TOKEN=${VAULT_TOKEN}" ... (the round-6 shape)
    "exec-env-secret": re.compile(rf"\benv\s+[\"']?{_SECRETISH}=[\"']?\$", re.I),
    # --password "${X}" / --password=$X (a -stdin or -file flag does not match)
    "password-flag": re.compile(r"--password(?:=|\s+)[\"']?\$"),
    # -H "Authorization: Bearer $X"
    "bearer-header": re.compile(r"-H\s+[\"']Authorization:\s*Bearer\s+\$", re.I),
    # -d "password=$X" / --data-urlencode "client_secret=$X" ...
    "secret-form-field": re.compile(
        r"(?:-d|--data(?:-urlencode|-raw|-binary)?)\s+[\"']?"
        r"(?:password|client_secret|refresh_token|device_code|secret|token)=\$",
        re.I,
    ),
    # curl ... -u "$A:$B"
    "curl-user": re.compile(r"\bcurl\b[^\n]*\s(?:-u|--user)\s+[\"']?\$"),
    # jq --arg token "$X"
    "jq-arg-secret": re.compile(
        rf"--arg\s+(?:token|pw|password|secret|key|{_SECRETISH})\s+[\"']?\$", re.I
    ),
    # psql --set "app_password=$X"
    "psql-set-secret": re.compile(r"--set\s+[\"']?\w*(?:password|secret)=\$", re.I),
    # vault kv put path password=$X / secret=$X / token=$X
    "vault-kv-value": re.compile(
        r"\bvault\s+kv\s+put\b[^\n]*\s(?:password|secret|token|key|api_key)=\$", re.I
    ),
    # docker exec -e NAME=$X  (use `-e NAME` with the value in the environment)
    "docker-env-value": re.compile(rf"(?:^|\s)-e\s+[\"']?{_SECRETISH}=[\"']?\$", re.I),
}

_MIN_FILES = 100  # scripts/** + Makefile tracked today (~140): a floor, not a target


def _tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "scripts", "Makefile"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [REPO / p for p in out.split("\0") if p]


def _logical_lines(text: str) -> list[str]:
    joined = re.sub(r"\\\n\s*", " ", text)
    return [
        ln
        for ln in joined.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


#: Python: a ``docker exec`` / subprocess argv list entry ``"-e", f"NAME={secret}"``
#: (the value belongs in the child's ``env=``; ``-e NAME`` copies it). Matched on
#: the whole text because a list spans lines.
PY_ARGV_SECRET = re.compile(rf"[\"']-e[\"'],\s*f?[\"']{_SECRETISH}=", re.I)


def scan(files: list[tuple[str, str]]) -> list[str]:
    hits: list[str] = []
    for name, text in files:
        if name.endswith(".py") and PY_ARGV_SECRET.search(text):
            hits.append(f"{name}: [py-argv-secret] a -e NAME=value argv entry")
        for ln in _logical_lines(text):
            for shape, rx in SHAPES.items():
                if rx.search(ln):
                    hits.append(f"{name}: [{shape}] {ln.strip()[:120]}")
    return hits


def _real_files() -> list[tuple[str, str]]:
    out = []
    for path in _tracked_files():
        try:
            out.append((str(path.relative_to(REPO)), path.read_text(encoding="utf-8")))
        except (UnicodeDecodeError, OSError):
            continue  # binary / vanished: not shell or python text
    return out


def test_the_scan_covers_the_expected_number_of_files() -> None:
    assert len(_real_files()) >= _MIN_FILES


def test_no_tracked_script_or_makefile_line_puts_a_secret_on_an_argv() -> None:
    assert scan(_real_files()) == []


#: shape -> a planted line that must be caught (the neuters).
_PLANTS = {
    "exec-env-secret": 'kubectl exec p -- env "VAULT_TOKEN=${VAULT_TOKEN}" vault kv get x',
    "password-flag": 'kcadm.sh config credentials --user admin --password "${PW}"',
    "bearer-header": 'curl -H "Authorization: Bearer $TOKEN" https://x',
    "secret-form-field": 'curl -d "client_secret=${CLIENT_SECRET}" https://x',
    "curl-user": 'curl -sf -u "$LF_PK:$LF_SK" http://x',
    "jq-arg-secret": 'jq --arg token "$BEARER" . f',
    "psql-set-secret": 'psql --set "app_password=${APP_PASSWORD}"',
    "vault-kv-value": "vault kv put kv/x password=$NEW_PW",
    "docker-env-value": "docker exec -e CLIENT_SECRET=$S c cmd",
}


def test_every_shape_has_a_plant() -> None:
    assert set(_PLANTS) == set(SHAPES)


def test_neuter_a_planted_python_argv_secret_turns_the_scan_red() -> None:
    planted = '    [\n        "docker",\n        "-e",\n        f"CLIENT_SECRET={secret}",\n    ]\n'
    hits = scan([("scripts/planted.py", planted)])
    assert any("[py-argv-secret]" in h for h in hits), hits


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_neuter_each_planted_shape_turns_the_scan_red(shape: str) -> None:
    hits = scan([("scripts/planted.sh", _PLANTS[shape] + "\n")])
    assert any(f"[{shape}]" in h for h in hits), (shape, hits)


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_neuter_a_backslash_continued_plant_is_still_caught(shape: str) -> None:
    first, _, rest = _PLANTS[shape].partition(" ")
    planted = f"{first} \\\n   {rest}\n"
    hits = scan([("scripts/planted.sh", planted)])
    assert any(f"[{shape}]" in h for h in hits), (shape, hits)


@pytest.mark.parametrize(
    "safe",
    [
        'kubectl exec -i p -- sh -c "$TEMPLATE" vault kv get x',
        "docker exec -e CLIENT_SECRET c cmd",
        "OC_TOKEN=\"$BEARER\" jq '.a = $ENV.OC_TOKEN' f",
        'curl -K <(printf \'header = "Authorization: Bearer %s"\\n\' "$T") https://x',
        'kcadm config credentials --user admin <<<"${PW}"',
        "psql --username=u --set ON_ERROR_STOP=on",
        "vault kv put kv/x password=-",
        '# curl -H "Authorization: Bearer $T" is documentation',
    ],
)
def test_the_allowed_forms_are_not_flagged(safe: str) -> None:
    assert scan([("scripts/ok.sh", safe + "\n")]) == []
