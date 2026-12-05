"""Which components probe 1 (pods-ready) expects, derived from the live release.

``verify.COMPONENT_SELECTORS`` is the full constant (tests import it); the set a
given release is checked against is derived here from two read-only facts about
the live cluster, and every doubt resolves to REQUIRED (a certifier fails
closed):

* **Object-storage backend.** MinIO is dropped only when the memory-server
  container's env has exactly one ``AUDITTRACE_OBJECT_STORAGE_BACKEND`` entry
  with a literal ``value`` of ``aws``. A missing entry, ``valueFrom``, two
  entries, any other value, an unreadable or non-object Deployment all keep
  MinIO required.
* **Console.** The console's three workloads (``<release>-librechat`` and
  ``<release>-librechat-bff`` Deployments, the ``<release>-librechat-mongodb``
  StatefulSet) are required unless each read is a definite ``False`` (NotFound):
  ``True`` and ``None`` (unreadable) are both required. When any console workload is
  present the others are required too, so a half-deployed console cannot pass by
  being absent.

Pure functions only: the cluster reads stay in ``verify.py``.
"""

from __future__ import annotations

from typing import Any

BACKEND_ENV_NAME = "AUDITTRACE_OBJECT_STORAGE_BACKEND"
AWS_BACKEND = "aws"

#: Console components, in COMPONENT_SELECTORS shape (``label-key``, ``value``).
CONSOLE_SELECTORS: dict[str, tuple[str, str]] = {
    "librechat": ("app.kubernetes.io/component", "librechat"),
    "librechat-bff": ("app.kubernetes.io/component", "librechat-bff"),
    "librechat-mongodb": ("app.kubernetes.io/component", "librechat-mongodb"),
}


def backend_is_aws(deployment: dict[str, Any], container: str) -> bool:
    """True only for the exact literal-``aws`` shape described in the module doc."""
    try:
        containers = deployment["spec"]["template"]["spec"]["containers"]
    except (KeyError, TypeError):
        return False
    if not isinstance(containers, list):
        return False
    named = [
        c for c in containers if isinstance(c, dict) and c.get("name") == container
    ]
    if len(named) != 1:
        return False
    env = named[0].get("env")
    if not isinstance(env, list):
        return False
    entries = [
        e for e in env if isinstance(e, dict) and e.get("name") == BACKEND_ENV_NAME
    ]
    if len(entries) != 1:
        return False
    entry = entries[0]
    return "valueFrom" not in entry and entry.get("value") == AWS_BACKEND


def expected_selectors(
    base: dict[str, tuple[str, str]],
    *,
    aws_backend: bool,
    console_states: dict[str, bool | None],
) -> dict[str, tuple[str, str]]:
    """The selector set to check. ``console_states`` maps a console component to
    the tri-state read of its workload (``True`` present, ``False`` NotFound,
    ``None`` unreadable); a component missing from it is treated as unreadable."""
    expected = {
        comp: sel for comp, sel in base.items() if not (aws_backend and comp == "minio")
    }
    states = {comp: console_states.get(comp) for comp in CONSOLE_SELECTORS}
    any_present = any(state is True for state in states.values())
    for comp, selector in CONSOLE_SELECTORS.items():
        if any_present or states[comp] is not False:
            expected[comp] = selector
    return expected
