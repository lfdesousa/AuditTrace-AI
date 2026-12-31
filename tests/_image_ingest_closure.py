"""IR-1 ADDENDUM-1 (S5) -- the transitive import closure of a set of modules, by AST (not a test module).

``closure(roots)`` follows every ``import`` and ``from ... import`` statement, at module level
AND inside functions (a lazy import is still an import), through the first-party package, and
returns the files reached. ``decoder_sites(files)`` lists every site that imports an image or
document decoder. Nothing is imported or executed: the sources are parsed.
"""

from __future__ import annotations

import ast
from pathlib import Path

#: Top-level names of libraries that decode image or page bytes. The guard is an EQUALITY on the
#: sites found, so a decoder missing from this list is the one gap; the content-control side has
#: the stronger pin (the decoder is importable in ONE package only).
DECODERS = frozenset({"PIL", "cv2", "imageio", "pillow_heif", "pyheif", "wand", "rawpy", "skimage", "pytesseract", "pymupdf", "fitz", "pdf2image"})


def _module_file(src: Path, dotted: str) -> Path | None:
    base = src.joinpath(*dotted.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def imports(path: Path, src: Path, package: str) -> tuple[set[Path], set[tuple[str, str]]]:
    """First-party files and third-party top-level names one file imports."""
    tree = ast.parse(path.read_text())
    here = path.relative_to(src).with_suffix("").parts
    here = here[:-1] if path.name != "__init__.py" else here[:-1]
    first: set[Path] = set()
    third: set[tuple[str, str]] = set()

    def add(dotted: str, names: tuple[str, ...] = ()) -> None:
        if dotted.split(".")[0] != package:
            third.add((str(path.relative_to(src)), dotted.split(".")[0]))
            return
        parts = dotted.split(".")
        for end in range(1, len(parts) + 1):  # every package on the way is executed too
            found = _module_file(src, ".".join(parts[:end]))
            if found is not None:
                first.add(found)
        for name in names:  # ``from pkg import submodule``
            found = _module_file(src, f"{dotted}.{name}")
            if found is not None:
                first.add(found)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = list(here[: len(here) - (node.level - 1)])
                dotted = ".".join(base + ([node.module] if node.module else []))
            else:
                dotted = node.module or ""
            if dotted:
                add(dotted, tuple(alias.name for alias in node.names))
    return first, third


def closure(roots: list[Path], src: Path, package: str) -> tuple[set[Path], set[tuple[str, str]]]:
    seen: set[Path] = set()
    third: set[tuple[str, str]] = set()
    todo = [root for root in roots if root.is_file()]
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        first, more = imports(path, src, package)
        third |= more
        todo.extend(first - seen)
    return seen, third


def decoder_sites(third: set[tuple[str, str]]) -> set[tuple[str, str]]:
    return {(path, name) for path, name in third if name in DECODERS}
