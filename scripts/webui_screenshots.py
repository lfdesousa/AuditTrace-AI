"""Render ``webui/index.html`` to PNG in light and dark (builder/reviewer tool).

    python -m scripts.webui_screenshots --ref <git ref> --name before
    python -m scripts.webui_screenshots                  # working file, name "after"

For each theme it writes ``<name>-<theme>.png`` (the page as loaded) and
``<name>-states-<theme>.png`` (a temporary copy with every hidden element shown,
its script removed and one chip of every class added; never committed).

The browser is headless Firefox with a throwaway profile per render. Before any
page is rendered, a probe page is rendered per theme and the script refuses to
continue (exit 1, nothing written to the output folder) unless the probe pixel is
``255 255 255`` in light and ``13 13 13`` in dark: a hand run once gave a light
page for the dark setting, so the colour-scheme emulation is checked, not assumed.

Work happens in ``$HOME/webui-screenshots-*``: the Firefox on the measuring host
could not read the system temp folder or a hidden folder at the top of ``$HOME``.
Screenshots are evidence for a human reader; they are never compared by hash.
"""

from __future__ import annotations

import argparse
import logging
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

logger = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[1]
PAGE_PATH = "webui/index.html"
DEFAULT_OUT = REPO / "docs" / "images" / "webui-style"
TIMEOUT_S = 120
LOADED_SIZE = "1100,900"
STATES_SIZE = "1100,2600"

THEMES = ("light", "dark")
EXPECTED_PIXEL = {"light": (255, 255, 255), "dark": (13, 13, 13)}
# Measured combination (see the module docstring for why a probe is mandatory).
FF_PREFS = {
    "dark": 'user_pref("ui.systemUsesDarkTheme", 1);\n',
    "light": (
        'user_pref("ui.systemUsesDarkTheme", 0);\n'
        'user_pref("layout.css.prefers-color-scheme.content-override", 1);\n'
    ),
}
PROBE_PAGE = (
    "<!doctype html><html><head><style>:root{--c: 255 255 255}"
    "@media (prefers-color-scheme: dark){:root{--c: 13 13 13}}"
    "html,body{margin:0;background:rgb(var(--c));height:100%}"
    "</style></head><body></body></html>"
)
CHIP_CLASSES = (
    "",
    "ok",
    "err",
    "warn",
    "sig-valid",
    "sig-invalid",
    "sig-tampered",
    "sig-untrusted",
    "sig-expired",
    "sig-none",
    "sig-runtime",
    "scan-pending",
    "scan-scanning",
    "scan-clean",
    "scan-rejected",
    "scan-failed",
    "scan-unrecoverable",
)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class ProbeError(RuntimeError):
    """The colour-scheme emulation did not give the expected probe pixel."""


def first_pixel(png: bytes) -> tuple[int, int, int]:
    """Return the RGB of pixel (0, 0) of an 8-bit RGB or RGBA PNG.

    The first scanline is filtered against an all-zero previous line and a zero
    left neighbour, so the stored bytes of its first pixel are the pixel for
    every filter type.
    """
    if not png.startswith(PNG_MAGIC):
        raise ValueError("not a PNG")
    pos, idat = len(PNG_MAGIC), b""
    channels = 0
    while pos < len(png):
        length, kind = struct.unpack(">I4s", png[pos : pos + 8])
        chunk = png[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            depth, colour_type = struct.unpack(">BB", chunk[8:10])
            if depth != 8 or colour_type not in (2, 6):
                raise ValueError(f"unsupported PNG: depth {depth} type {colour_type}")
            channels = 3 if colour_type == 2 else 4
        elif kind == b"IDAT":
            idat += chunk
    if not channels or not idat:
        raise ValueError("PNG without IHDR or IDAT")
    line = zlib.decompressobj().decompress(idat, 1 + channels)
    return (line[1], line[2], line[3])


def run_browser(
    browser: str, work: Path, theme: str, page: Path, out: Path, size: str
) -> bytes:
    """Render ``page`` under ``theme`` with a throwaway profile; return the PNG."""
    profile = work / f"profile-{theme}-{out.stem}"
    profile.mkdir()
    (profile / "user.js").write_text(FF_PREFS[theme], encoding="utf-8")
    subprocess.run(
        [
            browser,
            "--headless",
            "--no-remote",
            "--profile",
            str(profile),
            "--window-size",
            size,
            "--screenshot",
            str(out),
            page.as_uri(),
        ],
        check=True,
        capture_output=True,
        timeout=TIMEOUT_S,
    )
    return out.read_bytes()


def check_probes(browser: str, work: Path) -> None:
    """Refuse to continue unless both themes give their expected probe pixel."""
    probe = work / "probe.html"
    probe.write_text(PROBE_PAGE, encoding="utf-8")
    for theme in THEMES:
        out = work / f"probe-{theme}.png"
        pixel = first_pixel(run_browser(browser, work, theme, probe, out, "400,300"))
        logger.info("probe %s: %s", theme, pixel)
        if pixel != EXPECTED_PIXEL[theme]:
            raise ProbeError(
                f"probe pixel {pixel} in {theme}, expected {EXPECTED_PIXEL[theme]}"
            )


def _drop_hidden(match: re.Match[str]) -> str:
    words = [w for w in match.group(1).split() if w != "hidden"]
    return 'class="' + " ".join(words) + '"'


def states_page(page: str) -> str:
    """Return a static copy of ``page``: all shown, script removed, chips added."""
    head, rest = page.split("</head>", 1)
    markup, script = rest.split("<script", 1)
    tail = script.split("</script>", 1)[1]
    markup = re.sub(r"display:\s*none;?", "", markup)
    markup = re.sub(r'class="([^"]*)"', _drop_hidden, markup)
    chips = "".join(
        f'<span class="chip {c}">{c or "chip"}</span>' for c in CHIP_CLASSES
    )
    gallery = f'<div class="panel"><h2>Chip classes</h2>{chips}</div>'
    markup = markup.replace("<body>", f"<body>\n{gallery}", 1)
    return head + "</head>" + markup + tail


def page_source(ref: str | None) -> str:
    """The page at ``ref`` (git show) or the working file."""
    if ref is None:
        return (REPO / PAGE_PATH).read_text(encoding="utf-8")
    shown = subprocess.run(
        ["git", "-C", str(REPO), "show", f"{ref}:{PAGE_PATH}"],
        check=True,
        capture_output=True,
        timeout=TIMEOUT_S,
    )
    return shown.stdout.decode("utf-8")


def render_all(browser: str, ref: str | None, name: str, out_dir: Path) -> list[Path]:
    """Probe, render the 4 images in a scratch folder, then copy them to ``out_dir``."""
    source = page_source(ref)
    with tempfile.TemporaryDirectory(
        dir=Path.home(), prefix="webui-screenshots-"
    ) as tmp:
        work = Path(tmp)
        check_probes(browser, work)
        loaded = work / "page.html"
        loaded.write_text(source, encoding="utf-8")
        states = work / "states.html"
        states.write_text(states_page(source), encoding="utf-8")
        made: list[Path] = []
        for theme in THEMES:
            for page, label, size in (
                (loaded, name, LOADED_SIZE),
                (states, f"{name}-states", STATES_SIZE),
            ):
                shot = work / f"{label}-{theme}.png"
                run_browser(browser, work, theme, page, shot, size)
                made.append(shot)
        out_dir.mkdir(parents=True, exist_ok=True)
        return [Path(shutil.copy(shot, out_dir / shot.name)) for shot in made]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render webui/index.html to PNG in light and dark"
    )
    parser.add_argument("--ref", help="git ref whose page to render (default: file)")
    parser.add_argument("--name", help="file name prefix (default: before/after)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output folder")
    parser.add_argument("--browser", default="firefox", help="headless Firefox binary")
    args = parser.parse_args(argv)
    name = args.name or ("before" if args.ref else "after")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        written = render_all(args.browser, args.ref, name, args.out)
    except ProbeError as exc:
        logger.error("refusing to render: %s", exc)
        return 1
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        logger.error("render failed: %s", exc)
        return 1
    for path in written:
        logger.info("wrote %s", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
