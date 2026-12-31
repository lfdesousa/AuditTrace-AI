"""IR-1 ADDENDUM-1 (S5, B2) -- the engineering rules, extended by addition (not a test module).

``violations_a1`` is the base ``violations`` plus:

  R4b inside ``async def``: a call to an ``ImageStore`` method or to ``.read()`` that is neither
      awaited nor an argument of ``asyncio.to_thread`` (the base R4 names it and does not check it)
  R11 a read of a client file name: ``x.filename``, a ``"filename"`` literal, or a ``filename=`` /
      ``title=`` keyword

The same file is used on both sides (the content-control copy is byte-identical).
"""

from __future__ import annotations

import ast

try:  # the two repos keep the base rules under different module names
    from tests._image_ingest_ast_rules import violations
except ImportError:  # pragma: no cover - content-control layout
    from tests.unit._image_ast_rules import violations

STORE_METHODS = frozenset({"read", "open_read", "open_write", "write", "stat", "delete", "exists", "copy", "put_bytes", "get_bytes"})


def _async_calls(tree: ast.AST) -> list[ast.Call]:
    """Calls lexically inside an ``async def`` and not inside a nested plain ``def`` or lambda."""
    found: list[ast.Call] = []

    def walk(node: ast.AST, in_async: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.AsyncFunctionDef):
                walk(child, True)
            elif isinstance(child, (ast.FunctionDef, ast.Lambda)):
                walk(child, False)
            else:
                if in_async and isinstance(child, ast.Call):
                    found.append(child)
                walk(child, in_async)

    walk(tree, False)
    return found


def violations_a1(source: str, path: str = "<memory>") -> list[str]:
    tree = ast.parse(source)
    out = list(violations(source, path))
    excused: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            excused.add(id(node.value))
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("asyncio.to_thread", "to_thread"):
            excused |= {id(sub) for arg in node.args for sub in ast.walk(arg)}
    for call in _async_calls(tree):
        if isinstance(call.func, ast.Attribute) and call.func.attr in STORE_METHODS and id(call) not in excused:
            out.append(f"R4b {path}:{call.lineno} blocking store call .{call.func.attr}() in async def")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "filename":
            out.append(f"R11 {path}:{node.lineno} reads a client file name")
        elif isinstance(node, ast.Constant) and node.value == "filename":
            out.append(f"R11 {path}:{node.lineno} names a client file name")
        elif isinstance(node, ast.keyword) and node.arg in ("filename", "title"):
            out.append(f"R11 {path}:{node.value.lineno} passes a client file name")
    return out
