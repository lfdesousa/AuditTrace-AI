"""Two guards the hosted curator page needs beyond the ADDENDUM-2 chart file.

1. ``HOSTED_SCOPES`` (the scope string the page asks for when served from the front door) must be
   fully declared on the realm client ``audittrace-curator``. Keycloak refuses a login that asks
   for a scope the client does not declare (``invalid_scope``). Neuter: drop one scope from the
   curator client in the realm file, or add one to ``HOSTED_SCOPES`` -> RED.
2. ``scripts/webui_chart_sync.py`` keeps the chart's copy of the page and its CSP hashes in step
   with ``webui/index.html``. Neuter: make ``--check`` return 0 on drift, or drop the one-script
   guard -> RED.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts import webui_chart_sync as sync
from tests.test_chart_rendering import _find_workload, _render

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "webui" / "index.html"
ON = [
    "--set",
    "webui.enabled=true",
    "--set",
    "webui.publicOrigin=https://front.example.test",
    "--set",
    "keycloak.hostnameUrl=https://front.example.test",
    "--set",
    "console.enabled=true",
]


def _hosted_scopes(page: str) -> set[str]:
    m = re.search(r"const HOSTED_SCOPES = ('[^']*'(?:\s*\+\s*'[^']*')*);", page)
    assert m is not None, "HOSTED_SCOPES constant not found in webui/index.html"
    return set("".join(re.findall(r"'([^']*)'", m.group(1))).split())


def test_the_parser_reads_the_real_constant() -> None:
    scopes = _hosted_scopes(PAGE.read_text())
    assert "openid" in scopes
    assert len(scopes) == 11, sorted(scopes)


def test_every_hosted_scope_is_declared_on_the_curator_client() -> None:
    cm = _find_workload(_render(ON), "ConfigMap", "audittrace-keycloak-realm")
    realm = json.loads("\n".join(cm["data"].values()))
    client = next(c for c in realm["clients"] if c["clientId"] == "audittrace-curator")
    declared = set(client["defaultClientScopes"]) | set(client["optionalClientScopes"])
    asked = _hosted_scopes(PAGE.read_text()) - {"openid"}
    assert asked <= declared, f"invalid_scope when hosted: {sorted(asked - declared)}"


@pytest.fixture
def chart_copy(tmp_path: Path) -> Path:
    dest = tmp_path / "files"
    assert sync.main(["--chart-files", str(dest)]) == 0
    return dest


def test_sync_writes_the_page_byte_for_byte_and_the_hashes(chart_copy: Path) -> None:
    assert (chart_copy / "index.html").read_bytes() == PAGE.read_bytes()
    hashes = json.loads((chart_copy / "csp-hashes.json").read_text())
    assert set(hashes) == {"script", "style"}
    assert all(v.startswith("sha256-") for v in hashes.values())


def test_the_committed_chart_copy_is_in_sync() -> None:
    assert sync.main(["--check"]) == 0


def test_check_reports_drift_and_writes_nothing(chart_copy: Path) -> None:
    (chart_copy / "index.html").write_text("changed")
    assert sync.main(["--check", "--chart-files", str(chart_copy)]) == 1
    assert (chart_copy / "index.html").read_text() == "changed"
    assert sync.main(["--chart-files", str(chart_copy)]) == 0
    assert sync.main(["--check", "--chart-files", str(chart_copy)]) == 0


def test_check_reports_a_missing_hash_file(chart_copy: Path) -> None:
    (chart_copy / "csp-hashes.json").unlink()
    assert sync.main(["--check", "--chart-files", str(chart_copy)]) == 1


@pytest.mark.parametrize(
    "page",
    [
        "<style>a{}</style>",
        "<script>1</script><style>a{}</style><script>2</script>",
        "<script>1</script><style>a{}</style><style>b{}</style>",
        "<script>1</script><SCRIPT>2</SCRIPT><style>a{}</style>",
        '<script>1</script><script type="module">2</script><style>a{}</style>',
        "<SCRIPT>1</SCRIPT><style>a{}</style>",
        '<script src="x.js"></script><script>1</script><style>a{}</style>',
    ],
    ids=[
        "no-script",
        "two-scripts",
        "two-styles",
        "upper-case-second-script",
        "module-second-script",
        "only-an-upper-case-script",
        "external-script-beside-bare",
    ],
)
def test_the_page_must_hold_exactly_one_script_and_one_style(
    page: str, tmp_path: Path
) -> None:
    src = tmp_path / "index.html"
    src.write_text(page)
    with pytest.raises(ValueError, match="exactly one inline script"):
        sync.main(["--page", str(src), "--chart-files", str(tmp_path / "out")])
    assert not (tmp_path / "out").exists()


def test_the_script_is_read_with_the_shared_case_insensitive_pattern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hash source comes from ``_SCRIPT_BLOCK`` (case-insensitive, attributes allowed).

    Neuter: read the script with the exact-shape ``<script>(.*?)</script>`` regex -> RED.
    """
    assert sync._SCRIPT_BLOCK.flags & re.IGNORECASE
    assert sync._SCRIPT_BLOCK.findall('<SCRIPT type="x">a</SCRIPT >') == ["a"]
    page = "<script>real</script><style>s{}</style>"
    assert sync.csp_hashes(page)["script"] == sync.source_hash("real")
    # A stand-in pattern proves the read goes through the shared constant.
    monkeypatch.setattr(sync, "_SCRIPT_BLOCK", re.compile(r"<script>(r)eal</script>"))
    assert sync.csp_hashes(page)["script"] == sync.source_hash("r")
