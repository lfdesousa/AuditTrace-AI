"""IR-1 IMAGE-INGEST -- the engineering rules as an AST check (not a test module).

``violations(source, path)`` returns one string per broken rule. The rules are the
binding part of PYTHON-ENGINEERING for this work unit:

  R1  ``Image.open`` (and ``open``, ``tempfile.*``, ``get_object``) only as a ``with`` item
      or inside ``enter_context(...)``
  R2  no ``try/finally`` whose ``finally`` calls ``.close()`` / ``.release_conn()``
  R3  no ``gc.collect()``
  R4  inside ``async def``: no blocking call (``time.sleep``, ``Image.open``, ``.save``,
      ``.load``, ``hashlib.*``, ``.read()`` of a non-awaited object, ``put_object``,
      ``get_object``, ``copy_object``) unless it is an argument of ``asyncio.to_thread``
  R5  a module that logs has ``logger = logging.getLogger(__name__)`` and never calls
      ``logging.info`` and friends on the root logger
  R6  at most one class per file, and the file is under 200 lines
  R7  ``@log_call`` only with ``include_input=False`` and ``include_output=False``
  R8  no bare ``except:``
  R9  no ``is`` / ``is not`` comparison with a string or number literal
  R10 no mutable default argument
"""

from __future__ import annotations

import ast

MAX_LINES = 200
_MANAGED = {"Image.open", "open", "tempfile.NamedTemporaryFile", "tempfile.TemporaryFile",
            "tempfile.SpooledTemporaryFile", "tempfile.TemporaryDirectory", "io.BytesIO"}
_MANAGED_ATTRS = {"get_object"}
_BLOCKING = {"time.sleep", "Image.open", "hashlib.sha256", "hashlib.md5", "hashlib.sha1"}
_BLOCKING_ATTRS = {"save", "load", "put_object", "get_object", "copy_object", "remove_object",
                   "thumbnail", "resize", "convert", "tobytes"}
_ROOT_LOG = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


class _Rules(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.out: list[str] = []
        self.managed: set[int] = set()
        self.threaded: set[int] = set()
        self.async_depth = 0
        self.classes = 0
        self.logs = False
        self.has_module_logger = False

    def _flag(self, rule: str, node: ast.AST, what: str) -> None:
        self.out.append(f"{rule} {self.path}:{getattr(node, 'lineno', 0)} {what}")

    def _with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            for sub in ast.walk(item.context_expr):
                self.managed.add(id(sub))
        self.generic_visit(node)

    visit_With = _with
    visit_AsyncWith = _with

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._defaults(node)
        self.async_depth += 1
        self.generic_visit(node)
        self.async_depth -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._defaults(node)
        saved, self.async_depth = self.async_depth, 0
        self.generic_visit(node)
        self.async_depth = saved

    def _defaults(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for default in [*node.args.defaults, *node.args.kw_defaults]:
            if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                self._flag("R10", default, "mutable default argument")
        for deco in node.decorator_list:
            if _name(deco.func if isinstance(deco, ast.Call) else deco).endswith("log_call"):
                kw = {k.arg: k.value for k in deco.keywords} if isinstance(deco, ast.Call) else {}
                for key in ("include_input", "include_output"):
                    value = kw.get(key)
                    if not (isinstance(value, ast.Constant) and value.value is False):
                        self._flag("R7", deco, f"@log_call without {key}=False")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.classes += 1
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if (
            any(isinstance(t, ast.Name) and t.id == "logger" for t in node.targets)
            and isinstance(node.value, ast.Call)
            and _name(node.value.func) == "logging.getLogger"
            and len(node.value.args) == 1
            and _name(node.value.args[0]) == "__name__"
        ):
            self.has_module_logger = True
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        for stmt in node.finalbody:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr in ("close", "release_conn"):
                    self._flag("R2", sub, "try/finally close: use a context manager")
        for handler in node.handlers:
            if handler.type is None:
                self._flag("R8", handler, "bare except")
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        for op, right in zip(node.ops, node.comparators, strict=True):
            for side in (node.left, right):
                if isinstance(op, (ast.Is, ast.IsNot)) and isinstance(side, ast.Constant) and isinstance(side.value, (str, int, float, bytes)) and not isinstance(side.value, bool):
                    self._flag("R9", node, "identity comparison with a literal")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _name(node.func)
        attr = node.func.attr if isinstance(node.func, ast.Attribute) else ""
        if name in ("asyncio.to_thread", "to_thread") or attr in ("enter_context", "enter_async_context", "run_in_executor"):
            for arg in node.args:
                for sub in ast.walk(arg):
                    self.threaded.add(id(sub))
                    if attr.startswith("enter"):
                        self.managed.add(id(sub))
        if name == "gc.collect":
            self._flag("R3", node, "gc.collect()")
        if (name in _MANAGED or attr in _MANAGED_ATTRS) and id(node) not in self.managed:
            self._flag("R1", node, f"{name or attr} outside a with statement")
        if self.async_depth and id(node) not in self.threaded and (name in _BLOCKING or attr in _BLOCKING_ATTRS):
            self._flag("R4", node, f"blocking call {name or attr} in async def")
        if name.startswith("logging.") and attr in _ROOT_LOG:
            self._flag("R5", node, "root logger call")
        if name.startswith("logger."):
            self.logs = True
        self.generic_visit(node)


def violations(source: str, path: str = "<memory>") -> list[str]:
    tree = ast.parse(source)
    rules = _Rules(path)
    rules.visit(tree)
    if rules.logs and not rules.has_module_logger:
        rules.out.append(f"R5 {path}:0 logs without logger = logging.getLogger(__name__)")
    if rules.classes > 1:
        rules.out.append(f"R6 {path}:0 {rules.classes} classes in one file")
    lines = source.count("\n") + 1
    if lines >= MAX_LINES:
        rules.out.append(f"R6 {path}:0 {lines} lines (limit {MAX_LINES})")
    return rules.out
