"""``scripts/setup-vault.sh --route-keys-only / --route-keys-check`` (A2-R20, A3-R31).

The script runs in bash against a ``kubectl`` shim that records every call. A refusal
must leave ZERO ``vault kv put`` calls; an unknown argument must reach ``kubectl`` ZERO
times. Neuters: compare raw bytes (NB1), drop the folder check (NB3), treat an unreadable
shared key as "nothing to compare" (NB4), skip the Vault read (rule e), drop the unknown
argument refusal (GB7), print the presence line before the metadata read (GB5), pass the
value on argv (G12). No cluster or Vault is reached; every value is a dummy.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._argv_recorder import Run, leaks, run_script

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-vault.sh"

TOKEN = "hvs.FAKE-ROOT-TOKEN-0123456789abcdef"
ROUTE_KEY = "route-key-value-0123456789abcdef"
SHARED_KEY = "shared-llama-key-value-0123456789"
VAULT_SHARED = "vault-held-shared-key-9876543210"
PRESENT = "route-key present: kv/audittrace/llm/routes/infomaniak"

_KUBECTL = r"""
case "$*" in
  *"get nodes"*) echo "node-test" ;;
  *"get configmap"*kv-mount*) echo "mount=kv" ;;
  *" exec "*)
    case "$*" in
      *"kv metadata get"*)
        if [[ "$*" == *"${MISSING_PATH:-none-missing}"* ]]; then echo "No value found" >&2; exit 2; fi ;;
      *"kv get"*)
        case "${VAULT_GET:-value}" in
          value) printf '{"data":{"data":{"api_key":"%s"}}}\n' "${VAULT_SHARED}" ;;
          absent) echo "No value found at kv/data/audittrace/llm/api-key" >&2; exit 2 ;;
          value_warned) echo "Warning: throttled request" >&2
             printf '{"data":{"data":{"api_key":"%s"}}}\n' "${VAULT_SHARED}" ;;
          absent_warned) echo "Warning: throttled request" >&2
             echo "No value found at kv/data/audittrace/llm/api-key" >&2; exit 2 ;;
          forbidden) echo "Error making API request. Code: 403" >&2; exit 2 ;;
          nodata) echo '{"data":{"data":null}}' ;;
        esac ;;
    esac ;;
esac
"""
PASSTHROUGH = ("cat", "cut", "dirname", "grep", "python3", "realpath", "tr")


def _run(
    tmp_path: Path,
    args: tuple[str, ...],
    *,
    files: str | None = None,
    key_text: str | None = ROUTE_KEY + "\n",
    shared_text: str | None = SHARED_KEY + "\n",
    env: dict[str, str] | None = None,
) -> Run:
    shared = tmp_path / "shared"
    shared.mkdir(exist_ok=True)
    if shared_text is not None:
        (shared / "llama-api-key.txt").write_text(shared_text)
    other = tmp_path / "provider"
    other.mkdir(exist_ok=True)
    key_file = other / "llama-api-key.txt"
    if key_text is not None:
        key_file.write_text(key_text)
    work = tmp_path / "run"
    work.mkdir()
    return run_script(
        work,
        SCRIPT.read_text(),
        script_name="setup-vault.sh",
        passthrough=PASSTHROUGH,
        fakes={"kubectl": _KUBECTL},
        capture_stdin=("kubectl",),
        args=args,
        env={
            "VAULT_TOKEN": TOKEN,
            "AUDITTRACE_EXPECTED_NODE": "node-test",
            "SECRETS_DIR": str(shared),
            "AUDITTRACE_ROUTE_KEY_FILES": (
                f"infomaniak={key_file}" if files is None else files
            ),
            "VAULT_SHARED": VAULT_SHARED,
            **(env or {}),
        },
    )


def _puts(run: Run) -> list:
    return [c for c in run.calls if c.name == "kubectl" and "put" in c.argv]


def _assert_refused(run: Run) -> None:
    assert run.returncode != 0, run.stdout
    assert _puts(run) == [], [c.argv for c in _puts(run)]
    assert ROUTE_KEY not in run.stdout + run.stderr
    assert PRESENT not in run.stdout


class TestSeedingOneRouteKey:
    @pytest.mark.parametrize(
        "vault", ["value", "absent", "value_warned", "absent_warned"]
    )
    def test_a_distinct_key_is_written_once_through_stdin(self, tmp_path, vault):
        run = _run(tmp_path, ("--route-keys-only",), env={"VAULT_GET": vault})
        assert run.returncode == 0, run.stderr
        puts = _puts(run)
        assert len(puts) == 1
        assert puts[0].argv[-3:] == [
            "put",
            "kv/audittrace/llm/routes/infomaniak",
            "api_key=-",
        ]
        assert puts[0].stdin == TOKEN + "\n" + ROUTE_KEY
        assert leaks(run, [TOKEN, ROUTE_KEY, SHARED_KEY, VAULT_SHARED]) == []
        assert PRESENT not in run.stdout

    def test_no_other_secret_policy_or_role_is_written(self, tmp_path):
        run = _run(tmp_path, ("--route-keys-only",))
        writes = [
            c.argv
            for c in run.calls
            if c.name == "kubectl" and ({"write", "put", "enable"} & set(c.argv))
        ]
        assert len(writes) == 1, writes
        assert run.unknown == []


class TestTheSharedKeyIsNeverSeededAsARouteKey:
    @pytest.mark.parametrize(
        "key_text",
        [SHARED_KEY + "\n", SHARED_KEY, f"  {SHARED_KEY}\r\n  "],
        ids=["newline", "bare", "crlf_spaces"],
    )
    def test_the_shared_key_file_value_is_refused(self, tmp_path, key_text):
        _assert_refused(_run(tmp_path, ("--route-keys-only",), key_text=key_text))

    @pytest.mark.parametrize("vault", ["value", "value_warned"])
    def test_the_value_vault_holds_for_the_shared_key_is_refused(self, tmp_path, vault):
        _assert_refused(
            _run(
                tmp_path,
                ("--route-keys-only",),
                key_text=VAULT_SHARED + "\n",
                env={"VAULT_GET": vault},
            )
        )

    @pytest.mark.parametrize("vault", ["forbidden", "nodata"])
    def test_a_failed_vault_read_refuses(self, tmp_path, vault):
        _assert_refused(
            _run(tmp_path, ("--route-keys-only",), env={"VAULT_GET": vault})
        )

    @pytest.mark.parametrize("shared_text", [None, "", "  \n"])
    def test_a_missing_or_empty_shared_key_file_refuses(self, tmp_path, shared_text):
        _assert_refused(_run(tmp_path, ("--route-keys-only",), shared_text=shared_text))

    def test_an_unreadable_shared_key_file_refuses(self, tmp_path):
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "llama-api-key.txt").write_text(SHARED_KEY)
        (shared / "llama-api-key.txt").chmod(0)
        _assert_refused(_run(tmp_path, ("--route-keys-only",), shared_text=None))

    @pytest.mark.parametrize("how", ["inside", "symlink"])
    def test_a_key_file_in_the_shared_folder_is_refused(self, tmp_path, how):
        shared = tmp_path / "shared"
        shared.mkdir()
        inside = shared / "other.txt"
        inside.write_text(ROUTE_KEY)
        path = inside
        if how == "symlink":
            path = tmp_path / "link.txt"
            path.symlink_to(inside)
        _assert_refused(
            _run(tmp_path, ("--route-keys-only",), files=f"infomaniak={path}")
        )

    @pytest.mark.parametrize("key_text", [None, "", "short", "has'quote" + "a" * 30])
    def test_a_missing_empty_or_disallowed_key_is_refused(self, tmp_path, key_text):
        _assert_refused(_run(tmp_path, ("--route-keys-only",), key_text=key_text))

    @pytest.mark.parametrize(
        "files",
        [
            "infomaniak=provider/llama-api-key.txt",
            "Bad_Name=/abs/key",
            "infomaniak",
            "",
            "   ",
        ],
    )
    def test_a_bad_entry_or_an_empty_list_is_refused(self, tmp_path, files):
        _assert_refused(_run(tmp_path, ("--route-keys-only",), files=files))

    def test_one_bad_entry_writes_nothing_for_the_good_one(self, tmp_path):
        good = tmp_path / "provider" / "llama-api-key.txt"
        _assert_refused(
            _run(
                tmp_path,
                ("--route-keys-only",),
                files=f"infomaniak={good} second=/nonexistent/key",
            )
        )


class TestTheCheckFlag:
    def test_presence_is_printed_once_per_name_after_the_metadata_read(self, tmp_path):
        run = _run(tmp_path, ("--route-keys-check",))
        assert run.returncode == 0, run.stderr
        assert run.stdout.splitlines().count(PRESENT) == 1
        assert _puts(run) == []
        assert not [
            c
            for c in run.calls
            if "get" in c.argv
            and "kv" in c.argv
            and "metadata" not in c.argv
            and "exec" in c.argv
        ]

    def test_a_missing_path_exits_non_zero_and_prints_no_presence(self, tmp_path):
        run = _run(
            tmp_path,
            ("--route-keys-check",),
            env={"MISSING_PATH": "llm/routes/infomaniak"},
        )
        _assert_refused(run)

    def test_an_empty_list_is_a_failure(self, tmp_path):
        _assert_refused(_run(tmp_path, ("--route-keys-check",), files=""))


class TestArguments:
    @pytest.mark.parametrize(
        "args",
        [
            ("--route-keys",),
            ("--help",),
            ("",),
            ("--route-keys-only", "--route-keys-check"),
            ("--route-keys-only", "extra"),
        ],
    )
    def test_anything_unknown_refuses_before_any_kubectl_call(self, tmp_path, args):
        run = _run(tmp_path, args)
        assert run.returncode != 0
        assert run.called("kubectl") == []

    @pytest.mark.parametrize("flag", ["--route-keys-only", "--route-keys-check"])
    def test_both_flags_run_the_target_guard_first(self, tmp_path, flag):
        run = _run(tmp_path, (flag,), env={"AUDITTRACE_EXPECTED_NODE": "other-node"})
        assert run.returncode == 2
        assert not [c for c in run.called("kubectl") if "exec" in c.argv]
