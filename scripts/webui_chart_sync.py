#!/usr/bin/env python3
"""Sync the hosted curator page into the chart (SPEC webui corpus curator R5, ADDENDUM-2 section 6).

``make webui-chart-sync`` runs this. It copies ``webui/index.html`` byte for byte to
``charts/audittrace/files/webui/index.html`` and writes the two Content-Security-Policy source
hashes of that page (its one inline script and its one style block) to
``charts/audittrace/files/webui/csp-hashes.json``, which the nginx ConfigMap template reads. A hash is
never typed by hand: change the page, run the target, commit the three files together, or the chart
guards (``tests/test_chart_webui_curator.py`` C6 and C9) go RED.

``--check`` writes nothing and exits 1 when either chart file differs from what a sync would write.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "webui" / "index.html"
CHART_FILES = REPO / "charts" / "audittrace" / "files" / "webui"


def source_hash(text: str) -> str:
    """The CSP source expression (without quotes) for one inline block: sha256, base64."""
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


# One case-insensitive pattern for every script tag, whatever its attributes, so the
# CSP hash can never silently miss a block the browser would still execute.
_SCRIPT_OPEN = re.compile(r"<script\b", re.IGNORECASE)
_SCRIPT_CLOSE = re.compile(r"</script\b", re.IGNORECASE)
_SCRIPT_BLOCK = re.compile(
    r"<script\b[^>]*>(.*?)</script[^>]*>", re.DOTALL | re.IGNORECASE
)


def csp_hashes(page: str) -> dict[str, str]:
    """Hashes of the page's single inline script and single style block; refuse anything else.

    The script must be exactly one bare ``<script>`` ... ``</script>`` pair: any other
    opening or closing script tag (upper case, with attributes) is refused.
    """
    opens = len(_SCRIPT_OPEN.findall(page))
    closes = len(_SCRIPT_CLOSE.findall(page))
    if (
        opens != 1
        or closes != 1
        or page.count("<script>") != 1
        or page.count("</script>") != 1
    ):
        raise ValueError(
            "the page must hold exactly one inline script, a bare <script> block, and no "
            f"other script tag; found {opens} opening and {closes} closing script tags of any shape"
        )
    scripts = _SCRIPT_BLOCK.findall(page)
    styles = re.findall(r"<style>(.*?)</style>", page, re.S)
    if len(scripts) != 1 or len(styles) != 1:
        raise ValueError(
            f"the page must hold exactly one inline script and one style block, "
            f"found {len(scripts)} and {len(styles)}"
        )
    return {"script": source_hash(scripts[0]), "style": source_hash(styles[0])}


def expected_files(page: bytes) -> dict[str, bytes]:
    """File name -> exact bytes the chart directory must hold for this page."""
    hashes = csp_hashes(page.decode("utf-8"))
    return {
        "index.html": page,
        "csp-hashes.json": (json.dumps(hashes, indent=2) + "\n").encode(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="write nothing; exit 1 on drift"
    )
    parser.add_argument("--page", type=Path, default=PAGE)
    parser.add_argument("--chart-files", type=Path, default=CHART_FILES)
    args = parser.parse_args(argv)
    wanted = expected_files(args.page.read_bytes())
    drift = [
        name
        for name, data in wanted.items()
        if not (args.chart_files / name).is_file()
        or (args.chart_files / name).read_bytes() != data
    ]
    if args.check:
        if drift:
            logger.error("chart copy of the hosted page is stale: %s", ", ".join(drift))
            return 1
        return 0
    args.chart_files.mkdir(parents=True, exist_ok=True)
    for name, data in wanted.items():
        (args.chart_files / name).write_bytes(data)
    logger.info(
        "synced %d file(s) into %s (changed: %s)",
        len(wanted),
        args.chart_files,
        drift or "none",
    )
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
