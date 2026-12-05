"""``scripts/deploy-preflight.sh`` validates the deploy's OWN configuration.

Defects closed here:

* the preflight rendered with its own placeholder ``--set`` list and never the
  values files the deploy installs with, so it validated a different
  configuration from the one that would be applied;
* its dry-run filter called "provided port is already allocated" benign, which
  hid a real chart defect (a NodePort Service rendered without its namespace).

The script runs under real ``bash`` with stub ``helm`` / ``kubectl`` binaries
that record their argv (no cluster, no network, no real helm). Scratch files go
to a per-test ``PREFLIGHT_TMPDIR`` so parallel runs never share a path.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._hermetic_env import hermetic_env

REPO_ROOT = Path(__file__).resolve().parent.parent
PREFLIGHT = REPO_ROOT / "scripts" / "deploy-preflight.sh"
ANTI_AFFINITY = REPO_ROOT / "scripts" / "check-anti-affinity-deadlock.sh"

PLACEHOLDER_KEYS = (
    "vault.enabled=true",
    "secrets.minio.secretKey=preflight",
    "secrets.minio.kmsKey=preflight",
    "secrets.chromadb.token=preflight",
    "secrets.keycloak.adminPassword=preflight",
    "secrets.postgres.appPassword=preflight",
    "secrets.postgres.password=preflight",
    "secrets.redis.password=preflight",
    "secrets.summariser.password=preflight",
    "externalLLM.host=preflight.invalid",
    "observability.external.langfuseHost=preflight.invalid",
    "observability.external.tempoHost=preflight.invalid",
    "observability.external.lokiHost=preflight.invalid",
)

_STUB = f"""#!{sys.executable}
import json, os, sys
tool = os.path.basename(sys.argv[0])
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as fh:
    fh.write(json.dumps([tool] + args) + "\\n")
if tool == "helm":
    if args and args[0] == "template":
        print("kind: ConfigMap")
    sys.exit(0)
if tool == "kubectl":
    if "apply" in args:
        out = os.environ.get("DRYRUN_OUT", "")
        if not out and "yaml" in args:
            # the injector probe (check-vault-injector.sh, `-o yaml`): a healthy
            # injector names both sidecars; an empty output is now (correctly) unhealthy.
            out = "  - name: vault-agent-init\\n  - name: vault-agent\\n"
        sys.stdout.write(out)
        sys.exit(int(os.environ.get("DRYRUN_RC", "0")))
    if "pods" in args or "version" in args:
        sys.exit(0)
    if "nodes" in args:
        print("node-a")
        sys.exit(0)
    sys.exit(1)
sys.exit(1)
"""


class _CapturedError(Exception):
    """Raised by the capturing stand-in for the runner's subprocess seam."""


@dataclass
class Result:
    proc: subprocess.CompletedProcess[str]
    calls: list[list[str]]

    def helm(self, verb: str) -> list[str]:
        for call in self.calls:
            if call[0] == "helm" and call[1] == verb:
                return call
        raise AssertionError(f"no helm {verb} call recorded: {self.calls}")

    @property
    def out(self) -> str:
        return self.proc.stdout + self.proc.stderr


@pytest.fixture
def rig(tmp_path: Path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name in ("helm", "kubectl"):
        (stubs / name).write_text(_STUB)
        (stubs / name).chmod(0o755)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(PREFLIGHT, scripts / "deploy-preflight.sh")
    shutil.copy(ANTI_AFFINITY, scripts / "check-anti-affinity-deadlock.sh")
    (scripts / "check-anti-affinity-deadlock.sh").chmod(0o755)
    # The stubs are put first on PATH by the child bash itself (BASH_ENV), so the
    # spawn's own environment keeps the hermetic shim directory first (the suite's
    # cluster-tool guard checks it); the script then resolves helm and kubectl to
    # these recording stubs, never to a real cluster tool.
    bash_env = tmp_path / "bash_env.sh"
    bash_env.write_text(f'export PATH="{stubs}:$PATH"\n')
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")

    def run(
        *args: str,
        env: dict[str, str] | None = None,
        script: str = "deploy-preflight.sh",
    ) -> Result:
        base = {
            "PATH": "/usr/bin:/bin",
            "BASH_ENV": str(bash_env),
            "HOME": str(tmp_path),
            "STUB_LOG": str(log),
            "PREFLIGHT_TMPDIR": str(scratch),
            "CHART_DIR": "chart-dir",
        }
        proc = subprocess.run(
            ["bash", str(scripts / script), *args],
            capture_output=True,
            text=True,
            env=hermetic_env({**base, **(env or {})}),
            cwd=tmp_path,
            timeout=60,
        )
        calls = [json.loads(ln) for ln in log.read_text().splitlines() if ln]
        return Result(proc, calls)

    def make(*args: str) -> Result:
        # `make deploy-preflight` from the repo root: the real Makefile target and the
        # real script, with the recording stubs first on PATH (via BASH_ENV).
        proc = subprocess.run(
            ["make", "--no-print-directory", *args],
            capture_output=True,
            text=True,
            env=hermetic_env(
                {
                    "PATH": "/usr/bin:/bin",
                    "BASH_ENV": str(bash_env),
                    "HOME": str(tmp_path),
                    "STUB_LOG": str(log),
                    "PREFLIGHT_TMPDIR": str(scratch),
                }
            ),
            cwd=REPO_ROOT,
            timeout=120,
        )
        calls = [json.loads(ln) for ln in log.read_text().splitlines() if ln]
        return Result(proc, calls)

    run.make = make  # type: ignore[attr-defined]
    run.dir = tmp_path  # type: ignore[attr-defined]
    return run


def _values(rig, name: str) -> str:
    path = rig.dir / name
    path.write_text("memoryServer: {}\n")
    return str(path)


class TestValuesFileArguments:
    def test_no_values_file_keeps_the_placeholder_set_and_the_tag(self, rig) -> None:
        res = rig(env={"TAG": "tag-x"})
        assert res.proc.returncode == 0, res.out
        lint, tmpl = res.helm("lint"), res.helm("template")
        for key in PLACEHOLDER_KEYS:
            assert key in lint and key in tmpl
        assert "memoryServer.image.tag=tag-x" in tmpl
        assert "-f" not in lint and "-f" not in tmpl
        assert "values files:" not in res.out

    def test_repeated_dash_f_replaces_the_placeholders_in_lint_and_template(
        self, rig
    ) -> None:
        a, b = _values(rig, "a.yaml"), _values(rig, "b.yaml")
        res = rig("-f", a, "-f", b)
        assert res.proc.returncode == 0, res.out
        for call in (res.helm("lint"), res.helm("template")):
            assert call[call.index("-f") :][:4] == ["-f", a, "-f", b]
            assert not any(k in call for k in PLACEHOLDER_KEYS)
            assert "--set" not in call
        assert "values files:" in res.out

    def test_env_form_and_dash_f_both_accepted_env_first(self, rig) -> None:
        a, b, c = (_values(rig, n) for n in ("a.yaml", "b.yaml", "c.yaml"))
        res = rig("-f", c, env={"PREFLIGHT_VALUES": f"{a} {b}"})
        assert res.proc.returncode == 0, res.out
        files = [
            call[i + 1]
            for call in [res.helm("template")]
            for i, token in enumerate(call)
            if token == "-f"
        ]
        assert files == [a, b, c]

    @pytest.mark.parametrize("via", ["flag", "env"])
    def test_a_missing_file_fails_closed_naming_it(self, rig, via: str) -> None:
        good = _values(rig, "good.yaml")
        missing = str(rig.dir / "absent.yaml")
        if via == "flag":
            res = rig("-f", good, "-f", missing)
        else:
            res = rig(env={"PREFLIGHT_VALUES": f"{good} {missing}"})
        assert res.proc.returncode == 2
        assert f"values file not found: {missing}" in res.proc.stderr
        assert res.calls == [], "nothing may run before the files are validated"

    def test_dash_f_without_an_argument_and_unknown_arguments_exit_2(self, rig) -> None:
        assert rig("-f").proc.returncode == 2
        assert rig("--bogus").proc.returncode == 2

    def test_a_tag_beside_values_files_is_applied_after_them(self, rig) -> None:
        # The deploy sets memoryServer.image.tag on top of the overlays (P2), so the
        # preflight renders the same: the tag is honoured, never ignored, never refused.
        a = _values(rig, "a.yaml")
        res = rig("-f", a, env={"TAG": "tag-x"})
        assert res.proc.returncode == 0, res.out
        tmpl = res.helm("template")
        assert tmpl[tmpl.index("-f") :][:2] == ["-f", a]
        assert "memoryServer.image.tag=tag-x" in tmpl
        assert tmpl.index("memoryServer.image.tag=tag-x") > tmpl.index(a)
        for key in PLACEHOLDER_KEYS:
            assert key not in tmpl, "the overlays own the configuration"

    def test_the_runners_own_argv_and_env_pass_the_real_script(
        self, rig, tmp_path, monkeypatch
    ) -> None:
        # Drive the REAL DeployRunner.phase_preflight to capture the exact argv and
        # env it hands the script (TAG always set: image_tag is required), then run
        # the real script with them. A refusal of TAG-with-overlays fails here.
        from scripts.deploy import runner

        a, b = _values(rig, "a.yaml"), _values(rig, "b.yaml")
        seen: dict[str, object] = {}

        def capture(cmd, env=None, **_kw):
            seen["cmd"], seen["env"] = list(cmd), dict(env or {})
            raise _CapturedError  # stop here: the phases after the script are not under test

        monkeypatch.setattr(runner, "_run", capture)
        cfg = runner.DeployConfig(
            target_version="v1.36.0-rc1",
            out_dir=tmp_path / "runs",
            values_files=(Path(a), Path(b)),
        )
        with pytest.raises(_CapturedError):
            runner.DeployRunner(cfg).phase_preflight()
        cmd, env = seen["cmd"], seen["env"]
        assert cmd[0] == "bash" and cmd[2:] == ["-f", a, "-f", b]
        assert env["TAG"] == cfg.image_tag != ""
        res = rig(*cmd[2:], env=env)
        assert res.proc.returncode == 0, res.out
        assert f"memoryServer.image.tag={cfg.image_tag}" in res.helm("template")

    def test_make_deploy_preflight_with_a_tag_passes(self, rig) -> None:
        vf = _values(rig, "overlay.yaml")
        res = rig.make("deploy-preflight", "TAG=tag-x", f"VALUES_FILE={vf}")
        assert res.proc.returncode == 0, res.out
        assert "memoryServer.image.tag=tag-x" in res.helm("template")

    def test_an_empty_tag_with_values_files_is_not_a_conflict(self, rig) -> None:
        # `make deploy-preflight` always passes TAG="$(TAG)": empty when unset.
        a = _values(rig, "a.yaml")
        res = rig("-f", a, env={"TAG": ""})
        assert res.proc.returncode == 0, res.out
        assert "memoryServer.image.tag" not in res.helm("template")

    def test_the_anti_affinity_probe_receives_the_same_files(self, rig) -> None:
        a, b = _values(rig, "a.yaml"), _values(rig, "b.yaml")
        # the probe needs python3 + a rendered chart; only its helm argv matters here
        res = rig("-f", a, "-f", b)
        probe = [
            c
            for c in res.calls
            if c[0] == "helm" and c[1] == "template" and "-n" not in c
        ]
        assert probe, f"anti-affinity probe did not render: {res.calls}"
        assert probe[0][probe[0].index("-f") :][:4] == ["-f", a, "-f", b]

    def test_the_probe_alone_keeps_the_single_values_file_default(self, rig) -> None:
        res = rig(
            script="check-anti-affinity-deadlock.sh",
            env={"VALUES_FILE": "single.yaml"},
        )
        tmpl = [c for c in res.calls if c[:2] == ["helm", "template"]]
        assert tmpl and tmpl[0][-2:] == ["-f", "single.yaml"]


class TestDryRunFilter:
    def test_a_clean_dry_run_prints_ok(self, rig) -> None:
        res = rig()
        assert res.proc.returncode == 0, res.out
        assert "(3/6) kubectl apply --dry-run=server OK" in res.out

    def test_provided_port_already_allocated_is_a_real_error(self, rig) -> None:
        res = rig(
            env={
                "DRYRUN_RC": "1",
                "DRYRUN_OUT": (
                    "Error from server (Invalid): Service is invalid: "
                    "spec.ports[0].nodePort: Invalid value: 30889: "
                    "provided port is already allocated\n"
                ),
            }
        )
        assert res.proc.returncode == 2
        assert "provided port is already allocated" in res.proc.stderr
        assert "OK" not in res.out.split("(3/6)")[-1]

    @pytest.mark.parametrize(
        "line",
        [
            "error: v1 Endpoints is deprecated in v1.33+",
            "Error: resource Service/x is missing the kubectl.kubernetes.io/last-applied-configuration annotation",
        ],
        ids=["endpoints-deprecated", "missing-last-applied"],
    )
    def test_each_kept_benign_pattern_is_ignored(self, rig, line: str) -> None:
        res = rig(env={"DRYRUN_RC": "1", "DRYRUN_OUT": line + "\n"})
        assert res.proc.returncode == 0, res.out
        assert "only known-benign messages" in res.out

    def test_a_benign_line_next_to_a_real_error_still_fails(self, rig) -> None:
        res = rig(
            env={
                "DRYRUN_RC": "1",
                "DRYRUN_OUT": "error: v1 Endpoints is deprecated\nError from server (Forbidden): denied\n",
            }
        )
        assert res.proc.returncode == 2
        assert "Forbidden" in res.proc.stderr
