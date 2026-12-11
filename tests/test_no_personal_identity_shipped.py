"""No shipped file carries a personal identity as the seeded realm user.

The Keycloak realm import (the Helm chart copy and the Compose copy) seeds one
user. That user is a neutral placeholder: a fictional username, name and an
``.invalid`` address (RFC 2606), so a fresh install, a screenshot or a public
fork never carries a person's name or mailbox.

* the two realm JSON files seed exactly the placeholder identity, and the two
  copies agree;
* repo-wide: no tracked file contains the previous seeded address or the
  previous seeded username as a token, except the explicit, minimal
  ``HISTORY_EXCLUDED`` list (ADRs that quote the old user as history);
* the scan is not vacuous (it covers the tracked tree) and no exclusion is
  stale (each still holds a hit).

Falsifiability: the ``neuter`` tests feed the scanner a file carrying each
forbidden value and show it goes red, and re-seed the old user into a copy of
each realm file.
Mocks: none.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote_to_bytes

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REALMS = (
    "charts/audittrace/files/realm-audittrace.json",
    "keycloak/realm-audittrace.json",
)

#: The neutral placeholder the realm seeds.
PLACEHOLDER = {
    "username": "demo-user",
    "firstName": "Demo",
    "lastName": "User",
    "email": "demo-user@example.invalid",
}

# Assembled so this file does not itself contain the values it forbids.
OLD_ADDRESS = "lde.sousa" + "@gmail.com"
OLD_USERNAME = "lu" + "is"
OLD_FIRST = "Luis" + " Filipe"
OLD_LAST = "de" + " Sousa"

#: Lowercase token (not part of a longer word, so a hostname such as
#: a host name with the name inside a longer word is not a hit; ``kc-<name>-001`` and
#: ``user-<name>`` are).
_USERNAME_TOKEN = re.compile(rf"(?<![A-Za-z0-9]){OLD_USERNAME}(?![A-Za-z0-9])".encode())

#: Tracked files allowed to quote the old seeded user. Keep this list minimal:
#: every entry must still contain a hit (asserted below), so a stale entry fails.
HISTORY_EXCLUDED = frozenset(
    {
        "docs/ADR-026-multi-user-identity.md",
        "docs/ADR-027-minio-object-storage.md",
        "docs/ADR-032-oauth2-device-flow.md",
        # Object-store snapshots of the two ADRs above (binary xl.meta copies).
        "memory/episodic/ADR-026-multi-user-identity.md/xl.meta",
        "memory/episodic/ADR-027-minio-object-storage.md/xl.meta",
    }
)


def _tracked_files() -> dict[str, bytes]:
    """Every tracked regular file as raw bytes (no decoding, so a stray
    non-UTF-8 byte cannot hide a hit)."""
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


_JSON_U_ESCAPE = re.compile(rb"\\u([0-9a-fA-F]{4})")
_HTML_ENTITY = re.compile(rb"&#(?:x([0-9a-fA-F]{1,6})|([0-9]{1,7}));")


def _decode_escapes(raw: bytes) -> bytes:
    """``raw`` with URL escapes (``%40``), JSON ``\\uXXXX`` escapes and numeric
    HTML entities (``&#64;``, ``&#x40;``) decoded, to a fixed point (bounded), so
    an encoded copy of a forbidden value matches like the plain one. Escapes that
    decode to a non-ASCII character are left as is (neither forbidden value has one)."""

    def _chr(code: int) -> bytes:
        return bytes([code]) if code < 128 else b"?"

    for _ in range(4):
        before = raw
        raw = unquote_to_bytes(raw)
        raw = _JSON_U_ESCAPE.sub(lambda m: _chr(int(m.group(1), 16)), raw)
        raw = _HTML_ENTITY.sub(
            lambda m: _chr(int(m.group(1), 16) if m.group(1) else int(m.group(2))), raw
        )
        raw = raw.replace(b"&commat;", b"@")
        if raw == before:
            break
    return raw


def _has_hit(raw: bytes) -> bool:
    """The address matches case-insensitively (it names one mailbox however it is
    cased) and after decoding URL / JSON / HTML escapes; the username matches as a
    lowercase token (a capitalised word is prose, not the seeded login) after the
    same decoding."""
    for view in (raw, _decode_escapes(raw)):
        if OLD_ADDRESS.encode().lower() in view.lower():
            return True
        if _USERNAME_TOKEN.search(view) is not None:
            return True
    return False


def _hits(files: dict[str, bytes]) -> list[str]:
    return sorted(
        rel
        for rel, raw in files.items()
        if _has_hit(raw) and rel not in HISTORY_EXCLUDED
    )


def _parse_users(text: str) -> list[dict[str, Any]]:
    """The users of a realm file; the chart copy is a template, so only the
    ``users`` array (plain JSON, no template action inside it) is parsed."""
    start = text.index('"users": [')
    end = text.index("\n  ],", start) + 4
    return [
        u
        for u in json.loads("{" + text[start:end] + "}")["users"]
        if "serviceAccountClientId" not in u
    ]


def _service_account_users(text: str) -> list[dict[str, Any]]:
    """The service-account users of a realm file: they carry no person (no name,
    no address), only the realm roles that gate scopes (SPEC webui corpus curator)."""
    start = text.index('"users": [')
    end = text.index("\n  ],", start) + 4
    return [
        u
        for u in json.loads("{" + text[start:end] + "}")["users"]
        if "serviceAccountClientId" in u
    ]


def _seeded_users(rel: str) -> list[dict[str, Any]]:
    return _parse_users((REPO_ROOT / rel).read_text())


def _is_placeholder(users: list[dict[str, Any]]) -> bool:
    return len(users) == 1 and all(users[0].get(k) == v for k, v in PLACEHOLDER.items())


class TestSeededUser:
    @pytest.mark.parametrize("rel", REALMS)
    def test_the_realm_seeds_exactly_the_placeholder(self, rel: str) -> None:
        users = _seeded_users(rel)
        assert len(users) == 1, "positive control: one seeded user"
        assert _is_placeholder(users), rel

    @pytest.mark.parametrize("rel", REALMS)
    def test_service_account_users_carry_no_person(self, rel: str) -> None:
        """The one non-human user the realm seeds is the admin-client service account;
        it carries a username and roles only, and those VALUES are pinned: the
        username is the Keycloak-derived ``service-account-<client>``, the roles are
        exactly the three the spec grants. Neuter: set ``"username": "jdoe"``, add an
        ``email`` or a ``firstName``, or drop a gate role, in either copy -> RED."""
        sas = _service_account_users((REPO_ROOT / rel).read_text())
        assert [u["serviceAccountClientId"] for u in sas] == ["admin-client"], rel
        sa = sas[0]
        assert set(sa) <= {
            "username",
            "enabled",
            "serviceAccountClientId",
            "realmRoles",
        }, rel
        assert sa["username"] == "service-account-admin-client", rel
        assert sa["enabled"] is True, rel
        assert sorted(sa["realmRoles"]) == [
            "audittrace-admin",
            "corpus-curator",
            "default-roles-audittrace",
        ], rel

    def test_the_two_copies_agree_on_the_service_account_users(self) -> None:
        """Both realm copies carry the same service-account users (username,
        serviceAccountClientId, realm roles): a fresh Compose import must grant
        admin-client the same gate roles as the chart. Neuter: remove both gate
        roles from the user in ``keycloak/realm-audittrace.json`` -> RED."""
        a, b = (_service_account_users((REPO_ROOT / rel).read_text()) for rel in REALMS)
        assert len(a) == len(b) == 1, "positive control: one service account each"
        assert a == b

    def test_the_two_copies_agree(self) -> None:
        a, b = (_seeded_users(rel) for rel in REALMS)
        assert a == b

    @pytest.mark.parametrize("rel", REALMS)
    def test_the_placeholder_address_cannot_be_a_real_mailbox(self, rel: str) -> None:
        assert _seeded_users(rel)[0]["email"].endswith(".invalid")

    @pytest.mark.parametrize("field", sorted(PLACEHOLDER))
    @pytest.mark.parametrize("rel", REALMS)
    def test_neuter_an_old_identity_in_the_realm_is_detected(
        self, rel: str, field: str
    ) -> None:
        """Neuter: put one old value back into a copy of the realm text; the
        placeholder check goes red, and the repo scan too for the two fields it
        scans for (username, address)."""
        old = {
            "username": OLD_USERNAME,
            "firstName": OLD_FIRST,
            "lastName": OLD_LAST,
            "email": OLD_ADDRESS,
        }[field]
        text = (REPO_ROOT / rel).read_text()
        anchor = f'"{field}": "{PLACEHOLDER[field]}"'
        assert text.count(anchor) == 1
        neutered = text.replace(anchor, f'"{field}": "{old}"')
        assert _is_placeholder(_parse_users(text)), "positive control"
        assert not _is_placeholder(_parse_users(neutered))
        assert _has_hit(neutered.encode()) == (field in {"username", "email"})


class TestRepoWide:
    def test_the_scan_is_not_vacuous(self) -> None:
        files = _tracked_files()
        assert len(files) > 500, "the scan must cover the tracked tree"
        for must in (*REALMS, "charts/audittrace/Chart.yaml", "README.md"):
            assert must in files

    def test_no_shipped_file_carries_the_old_seeded_identity(self) -> None:
        assert _hits(_tracked_files()) == []

    def test_every_exclusion_is_still_needed(self) -> None:
        files = _tracked_files()
        for rel in HISTORY_EXCLUDED:
            assert _has_hit(files[rel]), f"stale exclusion: {rel}"

    @pytest.mark.parametrize(
        "content",
        [
            f"contact {OLD_ADDRESS}\n".encode(),
            f"contact {OLD_ADDRESS.upper()}\n".encode(),
            f"contact {OLD_ADDRESS.capitalize()}\n".encode(),
            f"contact {OLD_ADDRESS.replace('@', '%40')}\n".encode(),
            f"contact {OLD_ADDRESS.replace('@', '%40').upper()}\n".encode(),
            f'  "mail": "{OLD_ADDRESS.replace("@", chr(92) + "u0040")}"\n'.encode(),
            f"contact {OLD_ADDRESS.replace('@', '&#64;')}\n".encode(),
            f"contact {OLD_ADDRESS.replace('@', '&#x40;')}\n".encode(),
            f"contact {OLD_ADDRESS.replace('@', '%2540')}\n".encode(),
            f'  "username": "{OLD_USERNAME[0] + chr(92) + "u0075" + OLD_USERNAME[2:]}"\n'.encode(),
            f'  "username": "{OLD_USERNAME}",\n'.encode(),
            f"user_id=kc-{OLD_USERNAME}-001\n".encode(),
            f"log in as `{OLD_USERNAME}`\n".encode(),
            f"user={OLD_USERNAME}\n\xff\n".encode("latin-1"),
        ],
        ids=[
            "address",
            "address-upper",
            "address-capitalised",
            "address-url-encoded",
            "address-url-encoded-upper",
            "address-json-u-escape",
            "address-html-decimal",
            "address-html-hex",
            "address-double-url-encoded",
            "username-json-u-escape",
            "json-username",
            "hyphenated-id",
            "backticked",
            "non-utf8",
        ],
    )
    def test_neuter_each_old_value_is_detected(self, content: bytes) -> None:
        assert _hits({"docs/x.md": content}) == ["docs/x.md"]

    def test_neuter_an_excluded_path_is_not_reported_and_others_are(self) -> None:
        content = f"user {OLD_USERNAME}\n".encode()
        excluded = sorted(HISTORY_EXCLUDED)[0]
        assert _hits({excluded: content}) == []
        assert _hits({excluded: content, "docs/y.md": content}) == ["docs/y.md"]

    @pytest.mark.parametrize(
        "content",
        [b"pc" + OLD_USERNAME.encode() + b"linux\n", b"Luis wrote this\n", b"Luis\n"],
    )
    def test_a_hostname_or_a_capitalised_attribution_is_not_a_hit(
        self, content: bytes
    ) -> None:
        assert _hits({"docs/z.md": content}) == []
