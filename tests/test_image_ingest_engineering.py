"""IR-1 IMAGE-INGEST -- the engineering rules hold for every module of the work unit.

The checker is proved first: each rule has a snippet that MUST be flagged (the controls,
green today) and a clean snippet that must pass. Then the product packages are checked;
those tests are red until the packages exist and conform.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._image_ingest_ast_rules import MAX_LINES, violations

SRC = Path(__file__).resolve().parent.parent / "src" / "audittrace"
STORE = SRC / "services" / "image_store"
PACKAGES = (
    SRC / "services" / "image_ingest",
    SRC / "routes" / "memory_images",
    STORE / "abstract",
    STORE / "s3",
    STORE / "memory",
)

BAD: dict[str, str] = {
    "R1": "from PIL import Image\ndef f(p):\n    im = Image.open(p)\n    return im.size\n",
    "R2": "def f(r):\n    try:\n        return r.read()\n    finally:\n        r.close()\n",
    "R3": "import gc\ndef f():\n    gc.collect()\n",
    "R4": "import hashlib\nasync def f(b):\n    return hashlib.sha256(b).hexdigest()\n",
    "R5": "import logging\ndef f():\n    logging.info('x')\n",
    "R6": "class A:\n    pass\nclass B:\n    pass\n",
    "R7": "from audittrace.logging_config import log_call\n@log_call()\ndef f(name):\n    return name\n",
    "R8": "def f():\n    try:\n        return 1\n    except:\n        return 2\n",
    "R9": "def f(state):\n    return state is 'stored'\n",
    "R10": "def f(items=[]):\n    return items\n",
}
GOOD = '''\
import asyncio
import contextlib
import hashlib
import logging

from PIL import Image

from audittrace.logging_config import log_call

logger = logging.getLogger(__name__)


class Stage:
    @log_call(include_input=False, include_output=False)
    def size(self, path):
        with contextlib.ExitStack() as stack:
            im = stack.enter_context(Image.open(path))
            return im.size

    async def digest(self, data):
        logger.info("image_ingest.fingerprint", extra={"bytes": len(data)})
        return await asyncio.to_thread(hashlib.sha256, data)

    def same(self, state):
        return state == "stored"
'''


@pytest.mark.parametrize("rule", sorted(BAD))
def test_control_the_checker_flags_each_rule(rule: str) -> None:
    assert any(v.startswith(rule + " ") for v in violations(BAD[rule])), rule


def test_control_the_checker_passes_clean_code() -> None:
    assert violations(GOOD) == []


def test_control_the_checker_flags_a_long_file() -> None:
    assert any(v.startswith("R6 ") for v in violations("x = 1\n" * MAX_LINES))


@pytest.mark.parametrize("package", PACKAGES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_the_package_exists_and_conforms(package: Path) -> None:
    modules = sorted(package.glob("*.py")) if package.is_dir() else []
    assert modules, f"{package} has no modules"
    found = [v for m in modules for v in violations(m.read_text(), str(m.relative_to(SRC)))]
    assert found == []


def test_the_intake_never_imports_a_decoder() -> None:
    """The memory server never decodes an upload: no module of the two packages imports PIL."""
    modules = [m for p in PACKAGES if p.is_dir() for m in p.glob("*.py")]
    assert modules, "the packages do not exist"
    assert [str(m) for m in modules if "import PIL" in m.read_text() or "from PIL" in m.read_text()] == []


def test_the_pipeline_never_names_a_backend() -> None:
    """The ingest package reaches storage through the registry and the ABCs only."""
    package = SRC / "services" / "image_ingest"
    modules = sorted(package.glob("*.py")) if package.is_dir() else []
    assert modules, "the package does not exist"
    banned = ("image_store.s3", "image_store.memory", "audittrace_object_storage", "boto3", "minio")
    assert [f"{m.name}: {b}" for m in modules for b in banned if b in m.read_text()] == []
