"""The operator file ``scripts/model-route-operator.zsh`` (A2-R21..R23, A3-R30..R33, C2).

Runs the shipped file under ``zsh -f`` with stubs for ``kubectl``, ``helm``, the
deploy wrapper and ``setup-vault.sh``. No cluster, Vault or provider is reached.

Neuters: write the state file after the wrapper; drop the flag check (NF1); accept an
exit code instead of the presence line (NF2); do not compare the ServiceEntry count
(NS1) or the Helm status (NS2); print the advice only when the wrapper fails (NS3);
compare only the manifest's files and count (NC1); compare the chart version instead of
the tree id; remove the ``rk_pin`` line from ``route_switch`` (C2).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._hermetic_env import hermetic_env

OPERATOR = Path(__file__).resolve().parents[1] / "scripts" / "model-route-operator.zsh"
ZSH = shutil.which("zsh")
TOKEN = "typed-vault-token-7"
PRESENT = "route-key present: kv/audittrace/llm/routes/infomaniak"
PREFIXES = ("swiss-ai/apertus", "qwen/qwen3.5-397b")
BASE_URL = "https://api.infomaniak.com/2/ai/123/openai/v1"


def _live(enabled: bool | None) -> str:
    routes = {} if enabled is None else {p: {"enabled": enabled} for p in PREFIXES}
    env = [{"name": "AUDITTRACE_MODEL_ROUTES", "value": json.dumps(routes)}]
    return json.dumps({"spec": {"template": {"spec": {"containers": [{"env": env}]}}}})


def _script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + text)
    path.chmod(0o755)
    return path


@dataclass
class Rig:
    """One temporary laptop: values folder, worktree, wrapper and stubs."""

    root: Path

    def __post_init__(self) -> None:
        self.values = self.root / "values"
        self.values.mkdir()
        self.stubs = self.root / "stubs"
        self.log = self.root / "calls.log"
        self.log.write_text("")
        self.ctl = self.root / "ctl"
        self.ctl.mkdir()
        (self.root / "kubeconfig").write_text("x")
        (self.root / "shared").mkdir()
        (self.root / "key.txt").write_text("provider-token-0123456789abcdef\n")
        (self.root / "inputs.json").write_text(
            json.dumps({"a": {"ai_base_url": BASE_URL}})
        )
        self.set_live(None)
        self.set(se="0", helm="deployed", rollout="0", wrapper_rc="0")
        _script(
            self.stubs / "kubectl",
            f'echo "kubectl $*" >> "{self.log}"\n'
            f'case "$*" in\n'
            f'  *"get deploy"*) cat "{self.ctl}/live.json" ;;\n'
            f'  *"rollout status"*) exit "$(cat "{self.ctl}/rollout")" ;;\n'
            f'  *"get serviceentry"*) n="$(cat "{self.ctl}/se")"\n'
            f'    [ "$n" = fail ] && exit 1\n'
            f'    for i in $(seq 1 "$n"); do echo "serviceentry.x/model-route-h$i"; done ;;\n'
            f"esac\n",
        )
        _script(
            self.stubs / "helm",
            f'echo "helm $*" >> "{self.log}"\n'
            f'printf \'[{{"revision":3,"status":"%s"}}]\\n\' "$(cat "{self.ctl}/helm")"\n',
        )
        self.worktree = self.make_worktree("wt")
        self.pointer(self.make_wrapper("w1", self.worktree))

    def set(self, **values: str) -> None:
        for name, value in values.items():
            (self.ctl / name).write_text(value)

    def set_live(self, enabled: bool | str | None) -> None:
        """``True`` / ``False`` / ``None`` (no route), ``"mixed"`` or ``"unknown"``."""
        if enabled == "unknown":
            text = "not json"
        elif enabled == "mixed":
            doc = json.loads(_live(True))
            env = doc["spec"]["template"]["spec"]["containers"][0]["env"][0]
            routes = json.loads(env["value"])
            routes[PREFIXES[0]]["enabled"] = False
            env["value"] = json.dumps(routes)
            text = json.dumps(doc)
        else:
            assert enabled is None or isinstance(enabled, bool)
            text = _live(enabled)
        (self.ctl / "live.json").write_text(text)

    def make_worktree(self, name: str, *, script: str | None = None) -> Path:
        wt = self.root / name
        body = script if script is not None else self.setup_vault_stub()
        _script(wt / "scripts" / "setup-vault.sh", body)
        return wt

    def setup_vault_stub(self, *, seed_rc: int = 0, present: str = PRESENT) -> str:
        return (
            "# knows --route-keys-only and --route-keys-check\n"
            f'flags="--route-keys-only --route-keys-check"\n'
            f'echo "setup-vault $1 token_len=${{#VAULT_TOKEN}}" >> "{self.log}"\n'
            f'[ "$1" = --route-keys-only ] && exit {seed_rc}\n'
            f'[ "$1" = --route-keys-check ] && echo "{present}"\n'
            "exit 0\n"
        )

    def old_setup_vault_stub(self) -> str:
        """A script from before the flags: it ignores them and writes in full."""
        return (
            "# --route-keys-only --route-keys-check (named in a comment only)\n"
            f'echo "vault kv put from the old script $*" >> "{self.log}"\n'
        )

    def make_wrapper(self, name: str, wt: Path) -> Path:
        return _script(
            self.root / name,
            f"RK_WORKTREE={wt}\n"
            f'echo "wrapper {name} state=$(grep -c \'enabled: true}}\' "{self.values}/values-laptop-infomaniak-route-state.yaml")" >> "{self.log}"\n'
            f'exit "$(cat "{self.ctl}/wrapper_rc")"\n',
        )

    def pointer(self, wrapper: Path) -> None:
        (self.values / "laptop-current-wrapper.path").write_text(f"{wrapper}\n")

    @property
    def state_file(self) -> Path:
        return self.values / "values-laptop-infomaniak-route-state.yaml"

    def calls(self, prefix: str = "") -> list[str]:
        return [c for c in self.log.read_text().splitlines() if c.startswith(prefix)]

    def zsh(
        self,
        commands: str,
        *,
        stdin: str = "",
        options: str = "",
        source: Path = OPERATOR,
        drop: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        assert ZSH, "zsh is required on PATH for the operator file tests"
        script = (
            f'export PATH="{self.stubs}:$PATH"\n'
            f'source "{source}"\n'
            f"{options}\n{commands}\n"
        )
        env = hermetic_env(
            HOME=str(self.root),
            RK_V=str(self.values),
            RK_KUBECONFIG=str(self.root / "kubeconfig"),
            RK_NODE="node-test",
            RK_SHARED_DIR=str(self.root / "shared"),
            RK_KEY_FILE=str(self.root / "key.txt"),
            RK_INPUTS=str(self.root / "inputs.json"),
        )
        for name in drop:
            del env[name]
        return subprocess.run(
            [ZSH, "-f", "-c", script],
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def _ready(
    rig: Rig, *, live: bool | str | None = None, state: bool | None = None
) -> None:
    proc = rig.zsh("rk_pin && rk_files")
    assert proc.returncode == 0, proc.stderr
    if state is not None:
        proc = rig.zsh(f"rk_pin && _rk_write_state {str(state).lower()}")
        assert proc.returncode == 0, proc.stderr
    rig.set_live(live)
    rig.log.write_text("")


def _switch(rig: Rig, want: str, **kwargs) -> subprocess.CompletedProcess[str]:
    return rig.zsh(
        f"rk_pin >/dev/null; route_switch {want}", stdin=TOKEN + "\n", **kwargs
    )


class TestPinAndSeed:
    def test_pin_without_a_pointer_is_refused(self, rig):
        (rig.values / "laptop-current-wrapper.path").unlink()
        proc = rig.zsh("rk_pin")
        assert proc.returncode == 1 and "is missing" in proc.stderr

    def test_the_default_node_name_is_the_lowercased_hostname(self, rig):
        # Kubernetes lowercases node names; setup-vault.sh compares exactly.
        # Neuter: drop the (L) flag in rk_pin and the mixed case survives.
        _script(rig.stubs / "hostname", "echo NodeMixedCase\n")
        proc = rig.zsh("rk_pin && printenv AUDITTRACE_EXPECTED_NODE", drop=("RK_NODE",))
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines()[-1] == "nodemixedcase"

    def test_an_explicit_node_name_is_used_as_given(self, rig):
        # Neuter: lowercase the whole expansion and the explicit case is lost.
        proc = rig.zsh(
            "RK_NODE=NodeExplicitCase; rk_pin && printenv AUDITTRACE_EXPECTED_NODE"
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines()[-1] == "NodeExplicitCase"

    def test_seed_runs_both_flags_under_one_token_and_unsets_it(self, rig):
        proc = rig.zsh(
            'rk_pin && rk_seed; print "rc=$? left=${+VAULT_TOKEN}"', stdin=TOKEN + "\n"
        )
        assert "rc=0 left=0" in proc.stdout, proc.stdout + proc.stderr
        assert "seeded and read back" in proc.stdout
        assert rig.calls("setup-vault") == [
            f"setup-vault --route-keys-only token_len={len(TOKEN)}",
            f"setup-vault --route-keys-check token_len={len(TOKEN)}",
        ]

    def test_a_refusing_seed_stops_the_chain(self, rig):
        rig.make_worktree("wt", script=rig.setup_vault_stub(seed_rc=1))
        proc = rig.zsh(
            'rk_pin && rk_seed && rk_files; print "rc=$? left=${+VAULT_TOKEN}"',
            stdin=TOKEN + "\n",
        )
        assert "rc=1 left=0" in proc.stdout
        assert len(rig.calls("setup-vault")) == 1
        assert not rig.state_file.exists()

    def test_a_missing_presence_line_is_not_seeded(self, rig):
        rig.make_worktree("wt", script=rig.setup_vault_stub(present="something else"))
        proc = rig.zsh('rk_pin && rk_seed; print "rc=$?"', stdin=TOKEN + "\n")
        assert "rc=1" in proc.stdout and "NOT SEEDED" in proc.stderr

    @pytest.mark.parametrize(
        ("key", "stdin"), [("bad'token", TOKEN + "\n"), (None, "\n")]
    )
    def test_a_bad_shape_or_an_empty_token_calls_nothing(self, rig, key, stdin):
        if key is not None:
            (rig.root / "key.txt").write_text(key)
        proc = rig.zsh("rk_pin && rk_seed", stdin=stdin)
        assert proc.returncode == 1 and rig.calls("setup-vault") == []

    def test_a_script_from_before_the_flags_is_never_run(self, rig):
        rig.make_worktree("wt", script=rig.old_setup_vault_stub())
        proc = rig.zsh('rk_pin && rk_seed; print "rc=$?"', stdin=TOKEN + "\n")
        assert "rc=1" in proc.stdout and rig.calls() == []

    def test_route_switch_on_with_an_old_script_changes_nothing(self, rig):
        _ready(rig)
        rig.make_worktree("wt", script=rig.old_setup_vault_stub())
        before = rig.state_file.read_text()
        proc = rig.zsh("route_switch on", stdin=TOKEN + "\n")
        assert proc.returncode == 1 and rig.calls() == []
        assert rig.state_file.read_text() == before


class TestFiles:
    def test_definition_ships_off_and_both_files_are_private(self, rig):
        proc = rig.zsh("rk_pin && rk_files; rk_state")
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines()[-1] == "off"
        for path in (
            rig.state_file,
            rig.values / "values-laptop-infomaniak-route.yaml",
        ):
            assert path.stat().st_mode & 0o777 == 0o600
        text = (rig.values / "values-laptop-infomaniak-route.yaml").read_text()
        assert (
            text.count("enabled: false") == 2
            and "vaultPath: llm/routes/infomaniak" in text
        )

    def test_an_existing_state_is_not_overwritten_even_with_noclobber(self, rig):
        _ready(rig, state=True)
        proc = rig.zsh(
            "rk_pin && rk_files && rk_files; rk_state", options="setopt noclobber"
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines()[-1] == "on"

    def test_an_unexpected_base_url_writes_nothing(self, rig):
        (rig.root / "inputs.json").write_text(
            json.dumps({"ai_base_url": "https://evil.invalid/v1"})
        )
        proc = rig.zsh("rk_pin && rk_files")
        assert proc.returncode == 1 and not rig.state_file.exists()


# (want, wrapper rc, rollout rc, live, serviceentries, helm status) -> confirmed
SWITCH = [
    ("off_all_good", "off", "0", "0", False, "0", "deployed", True),
    ("off_rollout_incomplete", "off", "0", "1", False, "0", "deployed", False),
    ("off_se_read_fails", "off", "0", "0", False, "fail", "deployed", False),
    ("off_helm_failed_live_on", "off", "0", "0", True, "1", "failed", False),
    ("off_pending_upgrade", "off", "0", "0", False, "0", "pending-upgrade", False),
    ("off_live_off_helm_failed", "off", "0", "0", False, "0", "failed", False),
    ("off_one_entry_left", "off", "0", "0", False, "1", "deployed", False),
    ("off_wrapper_fails", "off", "1", "0", False, "0", "deployed", False),
    ("on_all_good", "on", "0", "0", True, "1", "deployed", True),
    ("on_helm_failed", "on", "0", "0", True, "1", "failed", False),
    ("on_no_entry", "on", "0", "0", True, "0", "deployed", False),
    ("on_two_entries", "on", "0", "0", True, "2", "deployed", False),
    # The live env is the ONLY wrong fact: it says whether paid calls have stopped.
    ("off_live_still_on", "off", "0", "0", True, "0", "deployed", False),
    ("off_live_mixed", "off", "0", "0", "mixed", "0", "deployed", False),
    ("off_live_unknown", "off", "0", "0", "unknown", "0", "deployed", False),
    ("on_live_still_off", "on", "0", "0", False, "1", "deployed", False),
    ("on_live_mixed", "on", "0", "0", "mixed", "1", "deployed", False),
    ("on_live_unknown", "on", "0", "0", "unknown", "1", "deployed", False),
]


SEEDING = ("RK_KEY_FILE", "RK_SHARED_DIR", "RK_INPUTS")
REQUIRED = ("RK_V", *SEEDING)


class TestTheOperatorVariablesAreRequired:
    """No private location ships as a default: each one is a required ``RK_*``."""

    @pytest.mark.parametrize("name", REQUIRED)
    def test_pin_refuses_before_any_call_and_names_it(self, rig, name):
        proc = rig.zsh(
            "rk_pin && rk_seed && rk_files; print chain=$?; rk_seed; route_switch on",
            stdin=TOKEN + "\n",
            drop=(name,),
        )
        assert "chain=1" in proc.stdout, proc.stdout + proc.stderr
        assert f"set {name}" in proc.stderr, proc.stderr
        assert rig.calls() == []
        assert not rig.state_file.exists()

    def test_off_works_without_the_seeding_variables(self, rig):
        _ready(rig, live=False, state=True)
        proc = rig.zsh("route_switch off", drop=SEEDING)
        assert proc.returncode == 0, proc.stderr
        assert "ROUTE OFF CONFIRMED" in proc.stdout
        assert len(rig.calls("wrapper")) == 1 and rig.calls("setup-vault") == []

    def test_off_without_the_values_folder_refuses(self, rig):
        _ready(rig, live=False)
        proc = rig.zsh("route_switch off", drop=("RK_V",))
        assert proc.returncode == 1 and rig.calls("wrapper") == []
        assert "set RK_V" in proc.stderr

    def test_no_private_location_is_in_the_file(self):
        """The one home-relative default is kubectl's standard config path."""
        text = OPERATOR.read_text()
        assert "~/" not in text and "/home/" not in text
        assert text.count("$HOME") == text.count("$HOME/.kube/config") == 1


class TestTheSwitchReadsFiveFacts:
    @pytest.mark.parametrize("case", SWITCH, ids=[c[0] for c in SWITCH])
    def test_case(self, rig, case):
        _, want, wrapper_rc, rollout, live, se, helm, confirmed = case
        _ready(rig, live=live)
        rig.set(wrapper_rc=wrapper_rc, rollout=rollout, se=se, helm=helm)
        proc = _switch(rig, want)
        out = proc.stdout + proc.stderr
        assert (f"ROUTE {want.upper()} CONFIRMED" in proc.stdout) is confirmed, out
        assert (proc.returncode == 0) is confirmed, out
        if not confirmed:
            assert f"ROUTE {want.upper()} NOT CONFIRMED" in proc.stderr
        assert ("revoke the provider token" in proc.stderr) is (
            want == "off" and not confirmed
        )
        assert len(rig.calls("wrapper")) == 1
        assert rig.calls("wrapper")[0].endswith(
            "state=2" if want == "on" else "state=0"
        )
        assert not [c for c in rig.calls("helm") if " get " in c]

    def test_on_without_the_presence_line_leaves_the_state(self, rig):
        _ready(rig)
        rig.make_worktree("wt", script=rig.setup_vault_stub(present="nope"))
        before = rig.state_file.read_text()
        proc = _switch(rig, "on")
        assert proc.returncode == 1 and rig.calls("wrapper") == []
        assert rig.state_file.read_text() == before

    def test_off_needs_no_token_and_works_after_a_helm_rollback(self, rig):
        """C1: the old tree is reached by ``helm rollback``; live shows no route."""
        _ready(rig, live=None, state=True)
        rig.make_worktree("wt", script=rig.old_setup_vault_stub())
        proc = rig.zsh("route_switch off")
        assert proc.returncode == 0, proc.stderr
        assert "ROUTE OFF CONFIRMED" in proc.stdout
        assert len(rig.calls("wrapper")) == 1 and rig.calls("vault kv put") == []

    def test_off_with_ksh_arrays_is_confirmed(self, rig):
        _ready(rig, live=False)
        proc = _switch(rig, "off", options="setopt ksh_arrays")
        assert proc.returncode == 0, proc.stderr


class TestTheSwitchReReadsThePointer:
    """C2: an open terminal must not re-deploy the previous build."""

    def test_off_runs_the_wrapper_the_pointer_names_now(self, rig):
        _ready(rig, live=False)
        second = rig.make_wrapper("w2", rig.worktree)
        proc = rig.zsh(
            "rk_pin >/dev/null; "
            f'print -r -- "{second}" >| "{rig.values}/laptop-current-wrapper.path"; '
            "route_switch off"
        )
        assert proc.returncode == 0, proc.stderr
        assert [c.split()[1] for c in rig.calls("wrapper")] == ["w2"]

    def test_on_stops_when_the_pin_refuses(self, rig):
        _ready(rig)
        rig.make_worktree("wt", script=rig.old_setup_vault_stub())
        proc = rig.zsh("route_switch on", stdin=TOKEN + "\n")
        assert proc.returncode == 1 and rig.calls("wrapper") == []

    def test_off_with_no_pointer_refuses(self, rig):
        _ready(rig, live=False)
        (rig.values / "laptop-current-wrapper.path").unlink()
        proc = rig.zsh("route_switch off")
        assert proc.returncode == 1 and rig.calls("wrapper") == []

    def test_usage(self, rig):
        assert rig.zsh("route_switch maybe").returncode == 2


class Chain:
    """A git checkout holding the chart, three overlays and the recorded manifest."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.wt = rig.root / "chain-wt"
        chart = self.wt / "charts" / "audittrace"
        chart.mkdir(parents=True)
        (chart / "Chart.yaml").write_text("version: 1.0.0\n")
        (chart / "values.yaml").write_text("a: 1\n")
        self.git("init", "-q")
        self.git("add", "charts")
        self.commit("base")
        self.tree = self.git("rev-parse", "HEAD:charts/audittrace").strip()
        self.files = {}
        for name, leaf in (
            ("base", "base.yaml"),
            ("ov", "ov.yaml"),
            ("other", "OTHER.yaml"),
            ("def", "values-laptop-infomaniak-route.yaml"),
            ("state", "values-laptop-infomaniak-route-state.yaml"),
        ):
            path = rig.root / leaf
            path.write_text(f"{name}: 1\n")
            self.files[name] = path
        self.manifest = rig.root / "manifest"
        self.record(["base", "ov", "def"])
        self.runner = _script(rig.root / "runner", f'echo "runner $*" >> "{rig.log}"\n')

    def git(self, *args: str) -> str:
        return subprocess.run(
            [
                "git",
                "-C",
                str(self.wt),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            env=hermetic_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def commit(self, message: str) -> None:
        self.git("commit", "-qam", message, "--no-verify")

    def record(self, names: list[str]) -> None:
        listed = " ".join(str(self.files[n]) for n in names)
        proc = self.rig.zsh(f'rk_manifest {listed} >| "{self.manifest}"')
        assert proc.returncode == 0, proc.stderr

    def run(self, chain: list[str]) -> subprocess.CompletedProcess[str]:
        listed = " ".join(str(self.files.get(n, n)) for n in chain)
        return self.rig.zsh(
            f'rk_run_chain "{self.wt}" {self.tree} "{self.manifest}" '
            f'"{self.runner}" --target-version v0 -- {listed}'
        )


@pytest.fixture
def chain(rig: Rig) -> Chain:
    return Chain(rig)


GOOD = ["base", "ov", "def", "state"]


class TestTheChainGuard:
    def test_the_runner_receives_exactly_the_guarded_list(self, chain):
        proc = chain.run(GOOD)
        assert proc.returncode == 0, proc.stderr
        values = " ".join(f"--values {chain.files[n]}" for n in GOOD)
        assert chain.rig.calls("runner") == [f"runner --target-version v0 {values}"]

    def test_the_state_file_content_is_free(self, chain):
        chain.files["state"].write_text("changed: 2\n")
        assert chain.run(GOOD).returncode == 0

    @pytest.mark.parametrize(
        "given",
        [
            ["base", "other", "def", "state"],
            ["ov", "base", "def", "state"],
            ["base", "ov", "other", "def", "state"],
            ["base", "def", "state"],
            ["base", "ov", "state", "def"],
            ["base", "ov", "def"],
        ],
        ids=[
            "replaced",
            "reordered",
            "added",
            "left_out",
            "state_not_last",
            "no_state",
        ],
    )
    def test_another_list_is_refused(self, chain, given):
        proc = chain.run(given)
        assert proc.returncode == 1, proc.stdout
        assert chain.rig.calls("runner") == []

    def test_a_relative_path_is_refused(self, chain):
        proc = chain.run(["base.yaml", "ov", "def", "state"])
        assert proc.returncode == 1 and chain.rig.calls("runner") == []

    def test_a_changed_overlay_byte_is_refused(self, chain):
        chain.files["ov"].write_text("ov: 2\n")
        assert chain.run(GOOD).returncode == 1

    def test_an_uncommitted_chart_edit_is_refused(self, chain):
        (chain.wt / "charts/audittrace/values.yaml").write_text("a: 2\n")
        proc = chain.run(GOOD)
        assert proc.returncode == 1 and "uncommitted" in proc.stderr

    def test_changed_chart_content_with_the_same_version_is_refused(self, chain):
        (chain.wt / "charts/audittrace/values.yaml").write_text("a: 2\n")
        chain.commit("content only")
        proc = chain.run(GOOD)
        assert proc.returncode == 1 and "CONTENT differs" in proc.stderr
        assert chain.rig.calls("runner") == []

    def test_no_manifest_yet_is_refused(self, chain):
        chain.manifest.unlink()
        assert chain.run(GOOD).returncode == 1

    def test_manifest_refuses_a_relative_path(self, rig):
        assert rig.zsh("rk_manifest rel.yaml").returncode == 1
