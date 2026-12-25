"""B6 WEB-SEARCH-AUDITED ADDENDUM-2 (C6) -- ONE list of the new modules and ONE engine
for every AST guard (not a test module).

Gate r2 S4: three guards each built their own file list (``routes/web_search.py`` and
``services/web_search/*.py``), so the fetcher app, the policy route and the shared reader
were outside the banned calls, the client rule, the import rule and the ``@log_call``
rule; and nothing enforced PYTHON-ENGINEERING section 7 (module logger) or the section 9
rows for a bare ``except:`` and a mutable default argument.

``new_modules()`` is the only list. ``violations(source, name)`` is the only engine; the
controls feed it stand-in sources, the guard feeds it every file of the list.
"""

from __future__ import annotations

import ast
from pathlib import Path

import audittrace

ROOT = Path(audittrace.__file__).parent
SINGLE_FILES = ("routes/web_search.py", "routes/web_search_policy.py", "web_fetcher.py")
PACKAGES = ("services/web_search", "services/runtime_config")
#: Files the two packages must at least hold (spec section 10, ADDENDUM-1 4.1 and section 7).
REQUIRED = {
    "services/web_search": {
        "provider.py", "searxng_provider.py", "api_search_provider.py", "selection.py", "resolver.py", "page_fetcher.py", "page_text.py",
        "envelope.py", "errors.py", "metric.py", "policy.py", "read_policy.py", "policy_schema.py", "rate_limit.py", "local_page_fetcher.py",
        "remote_page_fetcher.py",
    },
    "services/runtime_config": {"reader.py", "store.py", "schema.py", "snapshot.py", "outcomes.py", "errors.py"},
}  # fmt: skip
BANNED_CALLS = {
    "gc.collect",
    "time.sleep",
    "requests.get",
    "requests.post",
    "requests.put",
    "requests.delete",
    "requests.request",
    "socket.getaddrinfo",
    "socket.gethostbyname",
}
ROOT_LOGGER_CALLS = {
    f"logging.{level}"
    for level in (
        "debug",
        "info",
        "warning",
        "warn",
        "error",
        "exception",
        "critical",
        "log",
    )
}
CLIENT_CALLS = {"httpx.AsyncClient", "httpx.Client", "AsyncClient", "Client"}
BANNED_FROM_IMPORTS = {"socket", "time", "asyncio", "requests", "gc", "logging"}
#: The one allowed client construction: the seam, called once and kept.
CLIENT_SEAMS = {("remote_page_fetcher.py", "build_client")}
MUTABLE_CALLS = {
    "list",
    "dict",
    "set",
    "bytearray",
    "defaultdict",
    "collections.defaultdict",
    "deque",
    "collections.deque",
}


def new_modules() -> list[Path]:
    """Every production module B6 adds. A missing file or package fails HERE, by name."""
    files = [ROOT / name for name in SINGLE_FILES]
    for package in PACKAGES:
        found = sorted((ROOT / package).glob("*.py"))
        missing = REQUIRED[package] - {f.name for f in found}
        assert not missing, f"{package}: missing {sorted(missing)}"
        files += found
    absent = [str(f.relative_to(ROOT)) for f in files if not f.is_file()]
    assert not absent, f"missing new modules: {absent}"
    return files


def _mutable(node: ast.expr | None) -> bool:
    if isinstance(
        node, ast.List | ast.Dict | ast.Set | ast.ListComp | ast.DictComp | ast.SetComp
    ):
        return True
    return isinstance(node, ast.Call) and ast.unparse(node.func) in MUTABLE_CALLS


def violations(source: str, name: str) -> list[str]:
    """Every rule of spec section 14 and ADDENDUM-1 sections 2 and 3 (S8), plus C6, that
    ``source`` breaks. ``name`` is the file name (the client seam is per file)."""
    tree = ast.parse(source)
    found: list[str] = []
    if len([n for n in tree.body if isinstance(n, ast.ClassDef)]) > 1:
        found.append(f"{name}: more than one class in the file")
    seam = {
        id(c)
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
        and (name, f.name) in CLIENT_SEAMS
        for c in ast.walk(f)
    }
    for node in ast.walk(tree):
        line = f"{name}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Try) and node.finalbody:
            found.append(f"{line} try/finally: use a context manager")
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            found.append(f"{line} bare except")
        if isinstance(node, ast.Call):
            called = ast.unparse(node.func)
            if called in BANNED_CALLS:
                found.append(f"{line} banned call {called}")
            if called in ROOT_LOGGER_CALLS:
                found.append(f"{line} root logger call {called}: use the module logger")
            if called in CLIENT_CALLS and id(node) not in seam:
                found.append(f"{line} client construction {called}")
        if isinstance(node, ast.ImportFrom):
            if node.module in BANNED_FROM_IMPORTS:
                found.append(
                    f"{line} from {node.module} import ...: write module.name at the call"
                )
            if (node.module or "").endswith("web_search.page_text"):
                found.append(
                    f"{line} from ...page_text import ...: call page_text.digest_page"
                )
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            if any(_mutable(d) for d in (*node.args.defaults, *node.args.kw_defaults)):
                found.append(f"{line} mutable default argument")
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for decorator in node.decorator_list:
                if "log_call" not in ast.unparse(decorator):
                    continue
                keywords = {
                    k.arg: ast.unparse(k.value)
                    for k in getattr(decorator, "keywords", [])
                }
                if (
                    keywords.get("include_input") != "False"
                    or keywords.get("include_output") != "False"
                ):
                    found.append(
                        f"{line} @log_call without include_input=False and include_output=False"
                    )
    loggers = [
        n
        for n in tree.body
        if isinstance(n, ast.Assign)
        and ast.unparse(n.value) == "logging.getLogger(__name__)"
    ]
    get_logger = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "logging.getLogger"
    ]
    uses_logging = any(
        isinstance(n, ast.Import) and any(a.name == "logging" for a in n.names)
        for n in ast.walk(tree)
    )
    if uses_logging and len(loggers) != 1:
        found.append(
            f"{name}: imports logging without exactly one module-level logging.getLogger(__name__)"
        )
    if len(get_logger) > len(loggers):
        found.append(
            f"{name}: a logger that is not logging.getLogger(__name__) at module level"
        )
    return found


#: Stand-in sources for the controls: (file name, source, the text the engine must report).
STAND_INS: dict[str, tuple[str, str, str]] = {
    "root-logger": (
        "x.py",
        "import logging\nlogger = logging.getLogger(__name__)\ndef f():\n    logging.info('done')\n",
        "root logger call logging.info",
    ),
    "root-logger-from-import": (
        "x.py",
        "from logging import info\n",
        "from logging import",
    ),
    "named-logger": (
        "x.py",
        "import logging\nlogger = logging.getLogger('audittrace')\n",
        "imports logging without exactly one",
    ),
    "bare-except": (
        "x.py",
        "def f():\n    try:\n        g()\n    except:\n        pass\n",
        "bare except",
    ),
    "mutable-default-list": (
        "x.py",
        "def f(hosts=[]):\n    return hosts\n",
        "mutable default argument",
    ),
    "mutable-default-kwonly-dict": (
        "x.py",
        "async def f(*, seen={}):\n    return seen\n",
        "mutable default argument",
    ),
    "mutable-default-call": (
        "x.py",
        "def f(seen=set()):\n    return seen\n",
        "mutable default argument",
    ),
    "try-finally": (
        "x.py",
        "def f(r):\n    try:\n        return r.read()\n    finally:\n        r.close()\n",
        "try/finally",
    ),
    "banned-call": (
        "x.py",
        "import time\ndef f():\n    time.sleep(1)\n",
        "banned call time.sleep",
    ),
    "client-per-request": (
        "web_fetcher.py",
        "import httpx\nasync def f():\n    async with httpx.AsyncClient() as c:\n        return c\n",
        "client construction httpx.AsyncClient",
    ),
    "client-outside-the-seam-file": (
        "reader.py",
        "import httpx\ndef build_client():\n    return httpx.AsyncClient()\n",
        "client construction httpx.AsyncClient",
    ),
    "from-asyncio-import": (
        "x.py",
        "from asyncio import to_thread\n",
        "from asyncio import",
    ),
    "log-call-default": (
        "x.py",
        "@log_call(logger=logger)\ndef f(q):\n    return q\n",
        "@log_call without",
    ),
    "two-classes": ("x.py", "class A: ...\nclass B: ...\n", "more than one class"),
}
CLEAN = (
    "remote_page_fetcher.py",
    "import logging\nimport httpx\nlogger = logging.getLogger(__name__)\n\n\ndef build_client():\n    return httpx.AsyncClient()\n\n\n"
    "class RemotePageFetcher:\n    def fetch(self, url, hosts=None, *, limit=3, names=()):\n        try:\n            return url\n        except ValueError:\n            logger.exception('fetch failed')\n            raise\n",
)
