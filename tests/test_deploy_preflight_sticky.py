"""#492: the runner's P0 preflight renders a release whose secrets are stored values.

A live laptop deploy aborted at P0 (``secrets.summariser.password is required``):
the laptop release keeps its secrets and hosts as stored Helm values
(``--reset-then-reuse-values``), absent from every ``-f`` file the runner passes,
and the strict preflight (files given, no placeholders) cannot render that.

The fix is an explicit preflight mode, ``PREFLIGHT_BASE=placeholders``, that the
RUNNER selects: the placeholders become a generated values file placed FIRST
(lowest precedence), the deploy's files on top, the tag after them. The cloud
lane's strict mode (no ``PREFLIGHT_BASE``) is unchanged and still refuses a
secret-less render.

These tests run the REAL ``DeployRunner.phase_preflight`` to obtain the exact argv
and env, then run the REAL script under real ``bash`` with the REAL ``helm
template`` against the REAL chart (the abort is a chart ``required`` error, so a
stub helm cannot reproduce it). Only ``kubectl`` is a stub (no cluster); the
``helm`` shim records argv and the content of every ``-f`` file at call time (the
generated file is removed on exit), then executes the real helm.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from tests._hermetic_env import hermetic_env

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART = REPO_ROOT / "charts" / "audittrace"
PREFLIGHT = REPO_ROOT / "scripts" / "deploy-preflight.sh"
ANTI_AFFINITY = REPO_ROOT / "scripts" / "check-anti-affinity-deadlock.sh"

# the files the laptop deploy passed (nothing in them carries a secret or a host)
LAPTOP_FILES = ("values-laptop.yaml", "values-langfuse-vault-off.yaml")

PLACEHOLDER_FLAT = {
    "vault.enabled": True,
    "secrets.minio.secretKey": "preflight",
    "secrets.minio.kmsKey": "preflight",
    "secrets.chromadb.token": "preflight",
    "secrets.keycloak.adminPassword": "preflight",
    "secrets.postgres.appPassword": "preflight",
    "secrets.postgres.password": "preflight",
    "secrets.redis.password": "preflight",
    "secrets.summariser.password": "preflight",
    "externalLLM.host": "preflight.invalid",
    "observability.external.langfuseHost": "preflight.invalid",
    "observability.external.tempoHost": "preflight.invalid",
    "observability.external.lokiHost": "preflight.invalid",
}

_HELM_SHIM = f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
files = {{}}
for i, a in enumerate(args):
    if a == "-f" and i + 1 < len(args):
        try:
            files[args[i + 1]] = open(args[i + 1]).read()
        except OSError:
            files[args[i + 1]] = None
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write(json.dumps({{"tool": "helm", "args": args, "files": files}}) + "\\n")
os.execv(os.environ["REAL_HELM"], [os.environ["REAL_HELM"]] + args)
"""

_KUBECTL_STUB = f"""#!{sys.executable}
import sys
args = sys.argv[1:]
if "nodes" in args:
    print("node-a")
    sys.exit(0)
sys.exit(0 if ("pods" in args or "apply" in args or "version" in args) else 1)
"""


class _CapturedError(Exception):
    """Raised by the capturing stand-in for the runner's subprocess seam."""


@dataclass
class Run:
    proc: subprocess.CompletedProcess[str]
    helm_calls: list[dict]
    scratch: Path

    @property
    def out(self) -> str:
        return self.proc.stdout + self.proc.stderr

    def template(self) -> dict:
        for call in self.helm_calls:
            if call["args"][0] == "template" and "-n" in call["args"]:
                return call
        raise AssertionError(f"no chart helm template call: {self.helm_calls}")

    def file_args(self, call: dict) -> list[str]:
        a = call["args"]
        return [a[i + 1] for i, t in enumerate(a) if t == "-f"]

    @property
    def rendered(self) -> str:
        return (self.scratch / "audittrace-helm-rendered.yaml").read_text()


@pytest.fixture
def rig(tmp_path: Path):
    real_helm = shutil.which("helm")
    assert real_helm, "helm is required on PATH for the chart tests"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "helm").write_text(_HELM_SHIM)
    (stubs / "kubectl").write_text(_KUBECTL_STUB)
    for name in ("helm", "kubectl"):
        (stubs / name).chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(PREFLIGHT, scripts / "deploy-preflight.sh")
    shutil.copy(ANTI_AFFINITY, scripts / "check-anti-affinity-deadlock.sh")
    (scripts / "check-anti-affinity-deadlock.sh").chmod(0o755)
    bash_env = tmp_path / "bash_env.sh"
    bash_env.write_text(f'export PATH="{stubs}:$PATH"\n')
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")

    def run(*args: str, env: dict[str, str] | None = None) -> Run:
        base = {
            "PATH": "/usr/bin:/bin",
            "BASH_ENV": str(bash_env),
            "HOME": str(tmp_path),
            "STUB_LOG": str(log),
            "REAL_HELM": real_helm,
            "PREFLIGHT_TMPDIR": str(scratch),
            "CHART_DIR": str(CHART),
        }
        proc = subprocess.run(
            ["bash", str(scripts / "deploy-preflight.sh"), *args],
            capture_output=True,
            text=True,
            env=hermetic_env({**base, **(env or {})}),
            cwd=tmp_path,
            timeout=180,
        )
        calls = [json.loads(ln) for ln in log.read_text().splitlines() if ln]
        return Run(proc, calls, scratch)

    run.dir = tmp_path  # type: ignore[attr-defined]
    return run


def _laptop_files() -> list[Path]:
    return [CHART / name for name in LAPTOP_FILES]


def _overlay(rig, **tag: str) -> Path:
    """The candidate image overlay a rc deploy adds (no secret, no host)."""
    path = rig.dir / "candidate.yaml"
    path.write_text(
        yaml.safe_dump({"memoryServer": {"image": {"tag": tag.get("tag", "rc1")}}})
    )
    return path


def _runner_p0(rig, tmp_path: Path, monkeypatch, files: list[Path]):
    """Drive the REAL ``phase_preflight``; return the argv and env it hands bash."""
    from scripts.deploy import runner

    seen: dict[str, object] = {}

    def capture(cmd, env=None, **_kw):
        seen["cmd"], seen["env"] = list(cmd), dict(env or {})
        raise _CapturedError

    monkeypatch.setattr(runner, "_run", capture)
    cfg = runner.DeployConfig(
        target_version="v1.36.0-rc1",
        out_dir=tmp_path / "runs",
        values_files=tuple(files),
    )
    with pytest.raises(_CapturedError):
        runner.DeployRunner(cfg).phase_preflight()
    return seen["cmd"], seen["env"], cfg


def _flatten(tree: dict, prefix: str = "") -> dict[str, object]:
    flat: dict[str, object] = {}
    for key, val in tree.items():
        path = f"{prefix}{key}"
        if isinstance(val, dict):
            flat.update(_flatten(val, path + "."))
        else:
            flat[path] = val
    return flat


class TestRunnerP0StickyRelease:
    def test_the_runner_p0_passes_a_release_whose_secrets_are_stored_values(
        self, rig, tmp_path, monkeypatch
    ) -> None:
        # The laptop deploy's exact files: no secret and no host in any of them.
        files = [*_laptop_files(), _overlay(rig)]
        cmd, env, cfg = _runner_p0(rig, tmp_path, monkeypatch, files)
        res = rig(*cmd[2:], env=env)
        assert res.proc.returncode == 0, res.out
        assert "mode=placeholder-base" in res.out
        tmpl = res.template()
        assert f"memoryServer.image.tag={cfg.image_tag}" in tmpl["args"]

    def test_the_placeholder_file_is_first_then_the_deploys_files_then_the_tag(
        self, rig, tmp_path, monkeypatch
    ) -> None:
        files = [*_laptop_files(), _overlay(rig)]
        cmd, env, cfg = _runner_p0(rig, tmp_path, monkeypatch, files)
        res = rig(*cmd[2:], env=env)
        assert res.proc.returncode == 0, res.out
        tmpl = res.template()
        given = res.file_args(tmpl)
        assert given[1:] == [str(f) for f in files], "deploy files keep their order"
        assert given[0] not in {str(f) for f in files}, "the placeholders lead"
        assert "--set" in tmpl["args"]
        assert (
            tmpl["args"].index(f"memoryServer.image.tag={cfg.image_tag}")
            > len(tmpl["args"]) - 3
        ), "the tag is set last, after every file"
        # every placeholder rides in the file, none as a --set (--set would outrank
        # the deploy's files)
        sets = [a for a in tmpl["args"] if "=" in a and not a.startswith("-")]
        assert sets == [f"memoryServer.image.tag={cfg.image_tag}"]
        assert _flatten(yaml.safe_load(tmpl["files"][given[0]])) == PLACEHOLDER_FLAT, (
            "the generated file carries exactly the strict default's placeholder set"
        )

    def test_a_value_in_a_deploy_file_beats_the_placeholder(self, rig) -> None:
        real = rig.dir / "real.yaml"
        real.write_text(
            yaml.safe_dump(
                {
                    "secrets": {"summariser": {"password": "real-sum-pass"}},
                    "externalLLM": {"host": "real-llm.example"},
                    "observability": {
                        "external": {
                            "langfuseHost": "real-lf.example",
                            "tempoHost": "real-tempo.example",
                            "lokiHost": "real-loki.example",
                        }
                    },
                }
            )
        )
        res = rig(
            *sum((["-f", str(f)] for f in [*_laptop_files(), real]), []),
            env={"PREFLIGHT_BASE": "placeholders"},
        )
        assert res.proc.returncode == 0, res.out
        assert "real-llm.example" in res.rendered
        assert "preflight.invalid" not in res.rendered, "a placeholder outranked a file"

    def test_the_generated_file_is_removed_on_success_and_on_failure(self, rig) -> None:
        ok = rig(
            *sum((["-f", str(f)] for f in _laptop_files()), []),
            env={"PREFLIGHT_BASE": "placeholders"},
        )
        assert ok.proc.returncode == 0, ok.out
        broken = rig.dir / "broken.yaml"
        broken.write_text("memoryServer: [unterminated\n")
        bad = rig("-f", str(broken), env={"PREFLIGHT_BASE": "placeholders"})
        assert bad.proc.returncode == 2, bad.out  # past the dir's creation, then fails
        assert "mode=placeholder-base" in bad.out
        for res in (ok, bad):
            leftovers = [p.name for p in res.scratch.iterdir() if "base" in p.name]
            assert leftovers == [], f"generated placeholder dir leaked: {leftovers}"

    def test_an_unknown_base_mode_is_refused(self, rig) -> None:
        res = rig(env={"PREFLIGHT_BASE": "bogus"})
        assert res.proc.returncode == 2
        assert "PREFLIGHT_BASE" in res.proc.stderr
        assert res.helm_calls == []


class TestStrictModeUnchanged:
    def test_strict_with_files_and_no_secrets_is_still_refused(self, rig) -> None:
        res = rig(*sum((["-f", str(f)] for f in _laptop_files()), []))
        assert res.proc.returncode == 2
        assert "secrets.summariser.password is required" in res.proc.stderr
        assert "mode=strict" in res.out

    def test_strict_keeps_the_exact_values_files_log_line(self, rig) -> None:
        a = rig.dir / "a.yaml"
        a.write_text("memoryServer: {}\n")
        res = rig("-f", str(a))
        assert (
            f"[preflight] values files: {a} (placeholder --set list not applied)"
            in res.out
        )
