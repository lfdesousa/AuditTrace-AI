"""``scripts/setup-vault.sh`` puts no secret on any argv.

The root token and EVERY seeded value reach the vault CLI through stdin: the
token as the first line of the ``kubectl exec -i`` stdin (a fixed, secret-free
``sh -c`` template in the pod reads it into the environment and ``exec``s
vault), the seeded values as one JSON object on stdin (``vault kv put <path> -``).

The whole script runs in bash against a ``kubectl`` shell function that records
every call's argv and stdin and answers the few read calls the script makes. The
asserted behaviour is: across EVERY recorded argv, and in stdout and stderr, the
token and none of the seed values appear (positive controls: the token and each
value DO appear on the recorded stdin of the call for the right path; every seed
path was written). The in-pod template is also executed here, against a fake
``vault``, to show it delivers the token as environment and the payload as stdin.

Falsifiability: the ``neuter`` tests restore each removed behaviour in a copy of
the script (token on argv, values on argv, the Redis sync value on argv) and show
the leak check goes red. Mocks: ``kubectl`` is a shell function (no cluster is
reached); ``vault`` runs only in the in-pod template test, as a recording fake.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._argv_recorder import bypass_shapes, leaks, run_script
from tests._hermetic_env import hermetic_env

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-vault.sh"

TOKEN = "hvs.FAKE-ROOT-TOKEN-0123456789abcdef"
REDIS_FROM_K8S = "k8s-redis-sync-value-Zq7"

#: seed path -> {key: seed file}; mirrors every ``seed_kv`` call of the script.
SEEDS: dict[str, dict[str, str]] = {
    "postgres/superuser": {"password": "postgres_password.txt"},
    "postgres/app": {"password": "postgres_password.txt"},
    "summariser/db": {"password": "postgres_password.txt"},
    "redis/main": {"password": "redis_password.txt"},
    "redis/memory-server": {"password": "redis_memory_server_password.txt"},
    "redis/console": {"password": "redis_console_password.txt"},
    "chromadb/main": {"token": "chroma_token.txt"},
    "minio/root": {
        "secret_key": "minio_secret_key.txt",
        "kms_master_key": "minio_kms_key.txt",
    },
    "langfuse/keys": {
        "public_key": "langfuse-public-key.txt",
        "secret_key": "langfuse-secret-key.txt",
    },
    "minio/audittrace_app": {
        "username": "minio_audittrace_app_user.txt",
        "password": "minio_audittrace_app_password.txt",
    },
    "minio/content_control": {
        "username": "minio_content_control_user.txt",
        "password": "minio_content_control_password.txt",
    },
    "docker-hub/pat": {
        "username": "docker_hub_username.txt",
        "pat": "docker_hub_pat.txt",
    },
    "rabbitmq/admin": {
        "username": "rabbitmq_user.txt",
        "password": "rabbitmq_password.txt",
        "erlang_cookie": "rabbitmq_erlang_cookie.txt",
    },
    "content-control/rabbitmq": {
        "username": "rabbitmq_content_control_user.txt",
        "password": "rabbitmq_content_control_password.txt",
    },
}
LLM_FILE = "llama-api-key.txt"


def _value(file: str) -> str:
    """Distinct, fictional, allow-list-safe value per file (also the llama key)."""
    return "fake-" + file.removesuffix(".txt").replace("_", "-") + "-value-0123456789"


ALL_FILES = sorted({f for keys in SEEDS.values() for f in keys.values()} | {LLM_FILE})
SEED_VALUES = sorted({_value(f) for f in ALL_FILES} | {REDIS_FROM_K8S})

#: The fake ``kubectl`` (a PATH shim): answers the few read calls the script makes.
#: Every OTHER external command the script runs is a recording pass-through shim.
_KUBECTL = r"""
case "$*" in
  *"get nodes"*) echo "node-test" ;;
  *"get configmap"*kv-mount*) echo "mount=kv" ;;
  *"get configmap"*go-template*) printf 'p1.hcl\nrole-r1.env\n' ;;
  *"get configmap"*'p1\.hcl'*) echo 'path "x" { capabilities = ["read"] }' ;;
  *"get configmap"*'role-r1\.env'*) printf 'bound_service_account_names=sa1\n\npolicies=p1\n' ;;
  *"get secret"*) printf '%s' "${REDIS_B64}" ;;
  *" exec "*)
    case "$*" in
      *" status "*) echo '{"sealed": false}' ;;
      *"secrets list"*) echo '{"kv/": {}}' ;;
      *"auth list"*) echo '{"kubernetes/": {}}' ;;
    esac ;;
esac
"""

#: EVERY external command setup-vault.sh runs, besides the fake ``kubectl``. An
#: external command not listed here fails the test (``Run.unknown``).
PASSTHROUGH = (
    "base64",
    "cat",
    "cut",
    "dirname",
    "grep",
    "python3",
    "sed",
    "sort",
    "tr",
)


@dataclass(frozen=True)
class Call:
    """One recorded external command (any command, not only ``kubectl``)."""

    name: str
    argv: list[str]
    stdin: str | None

    @property
    def vault_args(self) -> list[str]:
        """The arguments after the ``vault`` word of a kubectl exec (any shape)."""
        if self.name != "kubectl" or "vault" not in self.argv:
            return []
        return self.argv[self.argv.index("vault") + 1 :]


@dataclass(frozen=True)
class Run:
    returncode: int
    stdout: str
    stderr: str
    calls: list[Call]
    unknown: list[str]


def _make_secrets(tmp_path: Path, skip: frozenset[str] = frozenset()) -> Path:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in ALL_FILES:
        if name not in skip:
            (secrets / name).write_text(_value(name) + "\n")
    return secrets


def _run(
    tmp_path: Path, script_text: str | None = None, skip: frozenset[str] = frozenset()
) -> Run:
    secrets = _make_secrets(tmp_path, skip)
    result = run_script(
        tmp_path,
        script_text if script_text is not None else SCRIPT.read_text(),
        script_name="setup-vault.sh",
        passthrough=PASSTHROUGH,
        fakes={"kubectl": _KUBECTL},
        capture_stdin=("kubectl",),
        env={
            "VAULT_TOKEN": TOKEN,
            "AUDITTRACE_EXPECTED_NODE": "node-test",
            "SECRETS_DIR": str(secrets),
            "REDIS_B64": base64.b64encode(REDIS_FROM_K8S.encode()).decode(),
        },
    )
    return Run(
        result.returncode,
        result.stdout,
        result.stderr,
        [Call(c.name, c.argv, c.stdin) for c in result.calls],
        result.unknown,
    )


#: The exact in-pod ``sh -c`` template line (secret-free; the token is read from stdin).
POD_TEMPLATE_LINE = (
    "VAULT_POD_SH='IFS= read -r VAULT_TOKEN && export VAULT_TOKEN && "
    'exec vault "$@"\'\n'
)


def _template_pinned(text: str) -> bool:
    return POD_TEMPLATE_LINE in text


def _kv_puts(run: Run, path: str) -> list[Call]:
    return [
        c
        for c in run.calls
        if c.vault_args[:3] == ["kv", "put", f"kv/audittrace/{path}"]
    ]


def _leaks(run: Run) -> list[str]:
    """Where a secret shows outside a recorded stdin: the argv of ANY recorded
    external command, stdout or stderr."""
    return leaks(run, [TOKEN, *SEED_VALUES])  # type: ignore[arg-type]


@pytest.fixture(scope="module")
def good_run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    return _run(tmp_path_factory.mktemp("good"))


class TestNoSecretOnAnyArgv:
    def test_the_script_runs_to_completion(self, good_run: Run) -> None:
        assert good_run.returncode == 0, good_run.stderr
        assert "Vault configuration complete" in good_run.stdout

    def test_every_external_command_is_declared_and_recorded(
        self, good_run: Run
    ) -> None:
        """An unknown command (not in the shim directory) fails here, so the
        declared list is complete; each declared pass-through was really used,
        so the list is not padded; and the script names no command by an
        absolute path (that would bypass the PATH shims)."""
        assert good_run.unknown == []
        used = {c.name for c in good_run.calls}
        assert set(PASSTHROUGH) | {"kubectl"} == used, used ^ set(PASSTHROUGH)
        assert bypass_shapes(SCRIPT.read_text()) == []

    def test_the_pod_template_is_pinned_to_its_exact_text(self) -> None:
        """The ONLY command the in-pod shell may run before vault is `read`: any
        extra command (one carrying $VAULT_TOKEN, say) changes this line."""
        assert _template_pinned(SCRIPT.read_text())

    def test_positive_control_every_call_was_recorded(self, good_run: Run) -> None:
        execs = [c for c in good_run.calls if c.name == "kubectl" and "exec" in c.argv]
        # status, 2 lists (the enables are skipped), auth config, 1 policy, 1 role,
        # every seed path, the llama key and the Redis sync
        assert len(execs) == 6 + len(SEEDS) + 1 + 1, len(execs)
        assert all(c.stdin is not None for c in execs)

    def test_neither_the_token_nor_any_seed_value_is_on_any_argv_or_in_output(
        self, good_run: Run
    ) -> None:
        assert _leaks(good_run) == []

    def test_every_exec_carries_the_token_as_the_first_stdin_line(
        self, good_run: Run
    ) -> None:
        execs = [c for c in good_run.calls if c.name == "kubectl" and "exec" in c.argv]
        for call in execs:
            assert call.stdin is not None
            assert call.stdin.split("\n", 1)[0] == TOKEN, call.vault_args[:2]

    @pytest.mark.parametrize("path", sorted(SEEDS))
    def test_every_seed_path_is_written_via_stdin_json(
        self, good_run: Run, path: str
    ) -> None:
        puts = _kv_puts(good_run, path)
        assert puts, f"{path} was never written"
        expected = {k: _value(f) for k, f in SEEDS[path].items()}
        payloads = []
        for call in puts:
            assert call.vault_args[-1] == "-", call.vault_args
            assert call.stdin is not None
            first, payload = call.stdin.split("\n", 1)
            assert first == TOKEN
            payloads.append(json.loads(payload))
        if path == "redis/main":
            assert payloads == [expected, {"password": REDIS_FROM_K8S}]
        else:
            assert payloads == [expected]

    def test_the_llama_key_is_written_via_stdin(self, good_run: Run) -> None:
        puts = _kv_puts(good_run, "llm/api-key")
        assert len(puts) == 1 and puts[0].vault_args[-1] == "api_key=-"
        assert puts[0].stdin == TOKEN + "\n" + _value(LLM_FILE)

    def test_policies_and_roles_still_reach_vault(self, good_run: Run) -> None:
        policy = [c for c in good_run.calls if c.vault_args[:2] == ["policy", "write"]]
        assert [c.vault_args for c in policy] == [["policy", "write", "p1", "-"]]
        assert policy[0].stdin == TOKEN + '\npath "x" { capabilities = ["read"] }'
        role = [c for c in good_run.calls if c.vault_args[:1] == ["write"]]
        assert any(
            c.vault_args[:2] == ["write", "auth/kubernetes/role/r1"] for c in role
        )

    def test_a_missing_seed_file_skips_the_path_and_sends_nothing_for_it(
        self, tmp_path: Path
    ) -> None:
        run = _run(tmp_path, skip=frozenset({"chroma_token.txt"}))
        assert run.returncode == 0, run.stderr
        assert "skipped chromadb/main" in run.stdout
        assert not any("chromadb/main" in " ".join(c.argv) for c in run.calls)


def _template_env(fake_bin: Path, out: Path) -> dict[str, str]:
    """Hermetic child env whose first non-sentinel PATH entry is the fake ``vault``
    dir (the suite's guard keeps its own shim dir first on PATH)."""
    env = hermetic_env(OUT=str(out))
    sentinel = hermetic_env(base={"PATH": "/probe"})["PATH"].split(os.pathsep)[:-1]
    rest = [p for p in env["PATH"].split(os.pathsep) if p not in sentinel]
    env["PATH"] = os.pathsep.join([*sentinel, str(fake_bin), *rest])
    return env


class TestThePodTemplate:
    def test_the_template_puts_the_token_in_the_environment_and_the_payload_on_stdin(
        self, good_run: Run, tmp_path: Path
    ) -> None:
        call = _kv_puts(good_run, "minio/root")[0]
        i = call.argv.index("sh")
        assert call.argv[i + 1] == "-c" and call.argv[i + 3] == "vault"
        template = call.argv[i + 2]
        assert TOKEN not in template and "VAULT_TOKEN=" not in template

        fake = tmp_path / "bin"
        fake.mkdir()
        vault = fake / "vault"
        vault.write_text(
            '#!/bin/sh\nprintf "%s" "$VAULT_TOKEN" > "$OUT/env"\n'
            'printf "%s\\0" "$@" > "$OUT/argv"\ncat > "$OUT/stdin"\n'
        )
        vault.chmod(0o755)
        out = tmp_path / "out"
        out.mkdir()
        proc = subprocess.run(
            ["sh", "-c", template, "vault", *call.vault_args],
            input=call.stdin,
            capture_output=True,
            text=True,
            timeout=30,
            env=_template_env(fake, out),
        )
        assert proc.returncode == 0, proc.stderr
        assert (out / "env").read_text() == TOKEN
        assert (out / "stdin").read_text() == (call.stdin or "").split("\n", 1)[1]
        argv = (out / "argv").read_bytes().split(b"\0")[:-1]
        assert [a.decode() for a in argv] == call.vault_args
        assert TOKEN.encode() not in b"\0".join(argv)


def _old_helpers(text: str) -> str:
    """The pre-fix helpers: the token on the exec argv via busybox ``env``."""
    return re.sub(
        r"^vault_exec\(\) \{\n.*?^\}\n\nvault_exec_stdin\(\) \{\n.*?^\}\n",
        'vault_exec() {\n  kubectl -n "${NAMESPACE}" exec -i "${VAULT_POD}" -- \\\n'
        '    env "VAULT_TOKEN=${VAULT_TOKEN}" vault "$@"\n}\n\n'
        'vault_exec_stdin() {\n  kubectl -n "${NAMESPACE}" exec -i "${VAULT_POD}" -- \\\n'
        '    env "VAULT_TOKEN=${VAULT_TOKEN}" vault "$@"\n}\n',
        text,
        count=1,
        flags=re.M | re.S,
    )


def _old_seed_kv(text: str) -> str:
    """The pre-fix ``seed_kv``: the values as ``key=value`` argv entries."""
    new = (
        "seed_kv() {\n"
        '  local path="$1"; shift\n  local kv_args=()\n'
        '  for kv in "$@"; do\n'
        '    local key="${kv%%=*}"\n    local file="${kv##*=}"\n'
        '    if [[ ! -f "${SECRETS_DIR}/${file}" ]]; then return 0; fi\n'
        '    kv_args+=("${key}=$(cat "${SECRETS_DIR}/${file}")")\n  done\n'
        '  vault_exec kv put "${KV_MOUNT}/audittrace/${path}" "${kv_args[@]}" >/dev/null\n'
        "}\n"
    )
    return re.sub(
        r"^seed_kv\(\) \{\n.*?^\}\n", lambda _m: new, text, count=1, flags=re.M | re.S
    )


def _old_redis_sync(text: str) -> str:
    old = (
        "  printf '%s' \"${RPW_FROM_K8S}\" | kv_json_from_stdin password \\\n"
        '    | vault_exec_stdin kv put "${KV_MOUNT}/audittrace/redis/main" - >/dev/null\n'
    )
    assert old in text
    return text.replace(
        old,
        '  vault_exec kv put "${KV_MOUNT}/audittrace/redis/main" \\\n'
        '    password="${RPW_FROM_K8S}" >/dev/null\n',
    )


class TestNeuter:
    def test_neuter_the_token_on_argv_is_detected(self, tmp_path: Path) -> None:
        text = SCRIPT.read_text()
        neutered = _old_helpers(text)
        assert neutered != text
        leaks = _leaks(_run(tmp_path, neutered))
        assert any("hvs.FAKE-ROOT" in leak for leak in leaks), leaks

    def test_neuter_the_seed_values_on_argv_are_detected(self, tmp_path: Path) -> None:
        text = SCRIPT.read_text()
        neutered = _old_seed_kv(text)
        assert neutered != text
        leaks = _leaks(_run(tmp_path, neutered))
        assert any("fake-" in leak for leak in leaks), leaks

    def test_neuter_the_redis_sync_value_on_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        neutered = _old_redis_sync(SCRIPT.read_text())
        leaks = _leaks(_run(tmp_path, neutered))
        assert any("k8s-redis-sync" in leak for leak in leaks), leaks

    def test_neuter_a_secret_printed_to_stdout_is_detected(
        self, tmp_path: Path
    ) -> None:
        text = SCRIPT.read_text()
        anchor = 'echo "  ✓ Vault unsealed"'
        assert anchor in text
        leaks = _leaks(
            _run(tmp_path, text.replace(anchor, anchor + '\necho "t=${VAULT_TOKEN}"'))
        )
        assert any(leak.startswith("output") for leak in leaks), leaks

    def test_neuter_every_seed_value_on_a_host_python3_argv_is_detected(
        self, tmp_path: Path
    ) -> None:
        """V5b: a value on a HOST process's argv (python3), kubectl untouched."""
        text = SCRIPT.read_text()
        anchor = 'echo "🔐 setup-vault.sh — configuring Vault for AuditTrace-AI"'
        assert anchor in text
        extra = "\n".join(f"python3 -c 'pass' {_value(f)}" for f in ALL_FILES)
        leaks_ = _leaks(_run(tmp_path, text.replace(anchor, anchor + "\n" + extra)))
        assert any("python3 argv" in leak for leak in leaks_), leaks_

    def test_neuter_the_token_via_an_external_printf_is_detected(
        self, tmp_path: Path
    ) -> None:
        """V6: the token through /usr/bin/printf. An absolute-path command bypasses
        the PATH shims, so the static scan refuses it; the same token on a
        DECLARED external's argv (``tr``) is caught by the recorder."""
        text = SCRIPT.read_text()
        anchor = 'echo "  ✓ Vault unsealed"'
        assert anchor in text
        absolute = text.replace(
            anchor,
            anchor + "\n/usr/bin/printf '%s\\n' \"${VAULT_TOKEN}\" >/dev/null",
        )
        assert bypass_shapes(absolute) == ["/usr/bin/printf"]
        shimmed = text.replace(anchor, anchor + '\ntr -d "${VAULT_TOKEN}" <<<x')
        leaks_ = _leaks(_run(tmp_path, shimmed))
        assert any("tr argv" in leak for leak in leaks_), leaks_

    def test_neuter_an_extra_in_pod_command_carrying_the_token_is_detected(
        self,
    ) -> None:
        """V7: the template runs an extra command with $VAULT_TOKEN before vault
        (invisible on any host argv): only the exact-text pin can see it."""
        text = SCRIPT.read_text()
        assert _template_pinned(text)
        neutered = text.replace(
            "export VAULT_TOKEN && exec vault",
            'export VAULT_TOKEN && echo "$VAULT_TOKEN" >&2 && exec vault',
        )
        assert neutered != text
        assert not _template_pinned(neutered)
