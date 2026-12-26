"""Read compose files that use the Compose merge tags ``!override`` / ``!reset``.

``yaml.safe_load`` rejects those tags, and plain list concatenation is wrong for
them: Compose *appends* ``ports`` from an overlay unless the overlay tags the
list. This module parses the tags and models that one merge rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Tagged:
    """A sequence carrying a Compose merge tag (``override`` or ``reset``)."""

    tag: str
    value: list[Any]


class ComposeLoader(yaml.SafeLoader):
    """``SafeLoader`` plus the two Compose merge tags, on sequences only."""


def _construct_tagged(loader: ComposeLoader, node: yaml.Node) -> Tagged:
    if not isinstance(node, yaml.SequenceNode):
        raise yaml.constructor.ConstructorError(
            None, None, f"{node.tag} is only modelled on sequences", node.start_mark
        )
    return Tagged(node.tag.lstrip("!"), loader.construct_sequence(node, deep=True))


for _tag in ("!override", "!reset"):
    ComposeLoader.add_constructor(_tag, _construct_tagged)


def load_compose(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=ComposeLoader) or {}


def merged_ports(files: list[Path], service: str) -> list[Any]:
    """``ports`` of ``service`` after layering ``files`` in order."""
    ports: list[Any] = []
    for path in files:
        layer = load_compose(path).get("services", {}).get(service, {}).get("ports")
        if isinstance(layer, Tagged):
            ports = list(layer.value) if layer.tag == "override" else []
        elif layer is not None:
            ports.extend(layer)
    return ports
