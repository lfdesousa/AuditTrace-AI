"""console.librechat.models is rendered into the console's librechat.yaml.

The memory proxy forwards the model name unchanged (ADR-024), so a console
fronting a hosted API must offer that API's model name. The default list stays
``["audittrace-chat"]`` and the default render is unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._chart_cells import BASE_SET, CELLS, helm_run, objects

CONSOLE = (*BASE_SET, *CELLS["c4-vault-console"])


def _models(proc) -> Any:
    assert proc.returncode == 0, proc.stderr
    for doc in yaml.safe_load_all(proc.stdout):
        if (
            doc
            and doc.get("kind") == "ConfigMap"
            and "librechat.yaml" in (doc.get("data") or {})
        ):
            cfg = yaml.safe_load(doc["data"]["librechat.yaml"])
            return cfg["endpoints"]["custom"][0]["models"]["default"]
    raise AssertionError("librechat.yaml ConfigMap not rendered")


def _with(tmp_path: Path, models: Any):
    values = tmp_path / "models.yaml"
    values.write_text(json.dumps({"console": {"librechat": {"models": models}}}))
    return helm_run(CONSOLE, files=(values,))


def test_default_is_the_single_audittrace_chat_name() -> None:
    cfgmap = next(
        d
        for d in objects("c4-vault-console", "ConfigMap")
        if "librechat.yaml" in (d.get("data") or {})
    )
    text = cfgmap["data"]["librechat.yaml"]
    assert 'default: ["audittrace-chat"]' in text
    cfg = yaml.safe_load(text)
    assert cfg["endpoints"]["custom"][0]["models"]["default"] == ["audittrace-chat"]


def test_override_renders_the_given_names_in_order(tmp_path: Path) -> None:
    got = _models(_with(tmp_path, ["hosted-model-a", "hosted-model-b"]))
    assert got == ["hosted-model-a", "hosted-model-b"]


def test_a_name_needing_quoting_survives_as_data(tmp_path: Path) -> None:
    got = _models(_with(tmp_path, ['we"ird: name']))
    assert got == ['we"ird: name']


@pytest.mark.parametrize(
    "bad",
    [[], "hosted-model-a", [""], ["  "], [1], ["ok", None], {"a": "b"}],
    ids=["empty", "scalar", "blank", "spaces", "int", "null-entry", "mapping"],
)
def test_invalid_models_fail_closed(tmp_path: Path, bad: Any) -> None:
    proc = _with(tmp_path, bad)
    assert proc.returncode != 0
    assert "console.librechat.models" in proc.stderr
