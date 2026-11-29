"""Collecting or importing a Postgres test module must start no container.

Six modules used to call ``start_ephemeral_postgres`` at import, so every
``--collect-only`` (the README's way to count tests, ``test-count-badge.yml`` on every
push to main, an IDE) started real ``postgres:18.3`` containers and, when interrupted,
leaked them (PG-EPHEMERAL-ORPHANS). Now the one container is the session fixture
``shared_postgres_url``, started on first use.

The subprocess tests put a FAKE ``docker`` first on PATH: ``info`` succeeds, every other
command is logged and refused, so nothing real is started or removed.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fake_docker import child_env, hermetic_path, write_shim
from tests._shared_postgres import SHARED_POSTGRES_MODULES

REPO_ROOT = Path(__file__).resolve().parent.parent

_FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_DOCKER_LOG"
[ "$1" = "info" ] && exit 0
exit 1
"""

#: Names that bind a Postgres URL (or skip on its absence) at module level.
_BANNED = {
    "_ADMIN_URL",
    "_RESOLVED_URL",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "_SKIP_REASON",
}


def _run_with_fake_docker(tmp_path: Path, argv: list[str]) -> tuple[list[str], str]:
    """Run ``argv`` from the repo root; return (docker argv lines, combined output)."""
    bin_dir = tmp_path / "bin"
    write_shim(bin_dir, _FAKE_DOCKER)
    log = tmp_path / "docker.log"
    log.write_text("")
    env = child_env(
        {
            k: v
            for k, v in os.environ.items()
            if k not in {"AUDITTRACE_TEST_POSTGRES_URL", "RUN_TESTS_ID", "DOCKER_HOST"}
        },
        PATH=hermetic_path(bin_dir),
        FAKE_DOCKER_LOG=str(log),
    )
    result = subprocess.run(
        argv, cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=600
    )
    return log.read_text().splitlines(), result.stdout + result.stderr


def test_collect_only_of_every_shared_postgres_module_starts_no_container(
    tmp_path: Path,
):
    """Neuter N1: put ``_ADMIN_URL = start_ephemeral_postgres(...)`` back at module level
    in any listed module -> one ``run`` line and this goes RED."""
    modules = sorted(SHARED_POSTGRES_MODULES)
    assert modules, "the set is empty: the test would pass vacuously"
    calls, output = _run_with_fake_docker(
        tmp_path,
        [
            sys.executable,
            "-m",
            "pytest",
            *modules,
            "--collect-only",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
        ],
    )
    collected = [line for line in output.splitlines() if "::" in line]
    assert len(collected) > len(modules), f"collection looks broken:\n{output[-2000:]}"
    runs = [c for c in calls if c.startswith("run ")]
    assert runs == [], f"collection started containers: {runs}"


def test_importing_a_postgres_module_outside_pytest_starts_nothing(tmp_path: Path):
    """Neuter N1 (same as above) on the module the spec names."""
    calls, output = _run_with_fake_docker(
        tmp_path, [sys.executable, "-c", "import tests.test_rls_isolation"]
    )
    assert "Traceback" not in output, output
    assert [c for c in calls if c.startswith("run ")] == []


def _import_time_nodes(tree: ast.Module):
    """Every node evaluated when the module is imported: not a function body or a
    lambda, but yes decorators, default values and class bodies."""
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stack.extend([*node.decorator_list, *node.args.defaults])
        elif isinstance(node, ast.ClassDef):
            stack.extend([*node.decorator_list, *node.bases, *node.body])
        elif not isinstance(node, ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))


def _offences(tree: ast.Module) -> list[str]:
    found: list[str] = []
    for node in _import_time_nodes(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and name.id in _BANNED:
                        found.append(f"binds {name.id}")
        elif isinstance(node, ast.ImportFrom):
            found += [f"imports {a.name}" for a in node.names if a.name in _BANNED]
        elif isinstance(node, ast.Call):
            func = node.func
            callee = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            if callee == "skipif":
                used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                found += [f"skipif on {n}" for n in sorted(used & _BANNED)]
    return found


def test_no_shared_postgres_module_binds_a_url_at_module_level():
    """Neuter N9: ``from tests.test_acl_ownership_rls import _ADMIN_URL`` (or any
    module-level ``_ADMIN_URL = ...`` / ``skipif(_ADMIN_URL ...)``) in a listed module."""
    assert SHARED_POSTGRES_MODULES, "empty set: vacuous"
    offences = {
        relative: found
        for relative in sorted(SHARED_POSTGRES_MODULES)
        if (found := _offences(ast.parse((REPO_ROOT / relative).read_text())))
    }
    assert offences == {}


@pytest.mark.parametrize(
    "source",
    [
        "_ADMIN_URL = make()\n",
        "from tests.x import _ADMIN_URL\n",
        "POSTGRES_HOST, POSTGRES_PORT = parts()\n",
        "import pytest\nx = pytest.mark.skipif(_ADMIN_URL is None, reason='r')\n",
        "if True:\n    _RESOLVED_URL = f()\n",
        "@pytest.mark.skipif(_ADMIN_URL is None, reason=_SKIP_REASON)\ndef test_a():\n    pass\n",
    ],
)
def test_the_detector_sees_each_shape_it_guards_against(source: str):
    assert _offences(ast.parse(source)) != []


def test_the_detector_ignores_a_name_inside_a_function_body():
    assert (
        _offences(ast.parse("def f():\n    _ADMIN_URL = 1\n    return _ADMIN_URL\n"))
        == []
    )
