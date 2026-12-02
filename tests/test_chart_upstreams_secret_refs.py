"""Chart upstream base URLs, existing-Secret S3 keys, no default realm credential.

Additive chart options, hermetic (``helm template`` only).

* ``externalLLM.{chat,embed,summarizer}.baseUrl`` (default empty): empty
  keeps the in-cluster ``http://<release>-llm-<x>:<port>/v1`` value; set gives
  exactly one env entry per name, equal to the value.
* ``objectStorage.aws.existingSecret``: empty keeps the literal env
  values; set makes both key envs ``valueFrom.secretKeyRef`` and no literal
  reaches the render.
* at every render the Keycloak realm carries no ``credentials`` for any user (an
  internet-exposed fresh install must not ship a published password); the first
  password is set in the Keycloak admin console. There is no chart value for it.

Falsifiability (each guard alone, RED then restored): see the ``neuter`` tests,
which re-render a copy of the chart with the guard removed.
Mocks: none (helm is real, read-only).
"""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CHART_DIR = REPO_ROOT / "charts" / "audittrace"
MS_DEPLOYMENT = "audittrace-memory-server"

# Throwaway placeholders + FQDN-only host fields the chart needs to render.
_BASE = (
    "--set", "secrets.minio.secretKey=ci-test",
    "--set", "secrets.minio.kmsKey=ci-test",
    "--set", "secrets.chromadb.token=ci-test",
    "--set", "secrets.keycloak.adminPassword=ci-test",
    "--set", "secrets.postgres.appPassword=ci-test",
    "--set", "secrets.postgres.password=ci-test",
    "--set", "secrets.redis.password=ci-test",
    "--set", "secrets.summariser.password=ci-test",
    "--set", "externalLLM.host=llm.test.invalid",
    "--set", "observability.external.langfuseHost=langfuse.test.invalid",
    "--set", "observability.external.tempoHost=tempo.test.invalid",
    "--set", "observability.external.lokiHost=loki.test.invalid",
)  # fmt: skip
_AWS = (
    "--set", "objectStorage.backend=aws",
    "--set", "objectStorage.aws.bucket=b",
    "--set", "objectStorage.aws.region=r",
)  # fmt: skip
_AWS_STATIC = (*_AWS, "--set", "objectStorage.aws.useIRSA=false")
SENTINEL_AK = "AKIA-SENTINEL-LITERAL"
SENTINEL_SK = "sentinel-secret-literal"


def _run(chart: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm",
            "template",
            "audittrace",
            str(chart),
            "-n",
            "audittrace",
            *_BASE,
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )


@functools.cache
def _render(*args: str, chart: Path = CHART_DIR) -> tuple[dict[str, Any], ...]:
    result = _run(chart, args)
    assert result.returncode == 0, result.stderr
    return tuple(d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict))


@functools.cache
def _raw(*args: str, chart: Path = CHART_DIR) -> str:
    result = _run(chart, args)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _env(docs: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    dep = next(
        d
        for d in docs
        if d.get("kind") == "Deployment" and d["metadata"]["name"] == MS_DEPLOYMENT
    )
    return dep["spec"]["template"]["spec"]["containers"][0]["env"]


def _named(env: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [e for e in env if e["name"] == name]


def _copy_chart(tmp_path: Path) -> Path:
    dst = tmp_path / "audittrace"
    shutil.copytree(CHART_DIR, dst, symlinks=True)
    return dst


# ----------------------------------------------------------------------- P1
_UPSTREAMS = {
    "AUDITTRACE_LLAMA_URL": ("chat", "http://audittrace-llm-chat:11435/v1"),
    "AUDITTRACE_EMBED_URL": ("embed", "http://audittrace-llm-embed:11436/v1"),
    "AUDITTRACE_SUMMARIZER_URL": (
        "summarizer",
        "http://audittrace-llm-summarizer:11437/v1",
    ),
}


class TestP1UpstreamBaseUrls:
    @pytest.mark.parametrize("name", list(_UPSTREAMS))
    def test_empty_keeps_the_in_cluster_value(self, name: str) -> None:
        entries = _named(_env(_render()), name)
        assert entries == [{"name": name, "value": _UPSTREAMS[name][1]}]

    @pytest.mark.parametrize("name", list(_UPSTREAMS))
    def test_set_gives_exactly_one_entry_equal_to_the_value(self, name: str) -> None:
        comp = _UPSTREAMS[name][0]
        url = f"https://upstream.test.invalid/{comp}/v1"
        env = _env(_render("--set", f"externalLLM.{comp}.baseUrl={url}"))
        assert _named(env, name) == [{"name": name, "value": url}]
        # the other two names are untouched
        for other, (_c, default) in _UPSTREAMS.items():
            if other != name:
                assert _named(env, other) == [{"name": other, "value": default}]

    def test_all_three_set_with_the_bridge_services_off(self) -> None:
        args = ["--set", "externalLLM.enabled=false"]
        for name, (comp, _d) in _UPSTREAMS.items():
            args += [
                "--set",
                f"externalLLM.{comp}.baseUrl=https://h.test.invalid/{name}",
            ]
        docs = _render(*args)
        env = _env(docs)
        for name in _UPSTREAMS:
            assert _named(env, name) == [
                {"name": name, "value": f"https://h.test.invalid/{name}"}
            ]
        names = {d["metadata"]["name"] for d in docs if d.get("kind") == "Service"}
        assert not {"audittrace-llm-chat", "audittrace-llm-embed"} & names

    def test_neuter_template_ignores_the_value(self, tmp_path: Path) -> None:
        chart = _copy_chart(tmp_path)
        dep = chart / "templates/memory-server/deployment.yaml"
        text = dep.read_text()
        assert ".Values.externalLLM.chat.baseUrl | default" in text
        dep.write_text(
            text.replace(".Values.externalLLM.chat.baseUrl | default", '"" | default')
        )
        result = _run(
            chart, ("--set", "externalLLM.chat.baseUrl=https://x.test.invalid/v1")
        )
        assert result.returncode == 0, result.stderr
        assert "https://x.test.invalid/v1" not in result.stdout, (
            "the neutered template ignores the value, so the P1 'set' test above is falsifiable"
        )


# ----------------------------------------------------------------------- P3
_AK, _SK = "AUDITTRACE_AWS_ACCESS_KEY_ID", "AUDITTRACE_AWS_SECRET_ACCESS_KEY"
_LITERALS = (
    "--set", f"objectStorage.aws.accessKeyId={SENTINEL_AK}",
    "--set", f"objectStorage.aws.secretAccessKey={SENTINEL_SK}",
)  # fmt: skip
_EXISTING = (
    "--set", "objectStorage.aws.existingSecret=s3-keys",
    "--set", "objectStorage.aws.existingSecretKeys.accessKeyId=ak",
    "--set", "objectStorage.aws.existingSecretKeys.secretAccessKey=sk",
)  # fmt: skip


class TestP3ExistingSecret:
    def test_empty_keeps_the_literal_env_values(self) -> None:
        env = _env(_render(*_AWS_STATIC, *_LITERALS))
        assert _named(env, _AK) == [{"name": _AK, "value": SENTINEL_AK}]
        assert _named(env, _SK) == [{"name": _SK, "value": SENTINEL_SK}]

    def test_set_uses_secret_key_ref_and_no_literal(self) -> None:
        args = (*_AWS_STATIC, *_EXISTING)
        env = _env(_render(*args))
        for name, key in ((_AK, "ak"), (_SK, "sk")):
            entries = _named(env, name)
            assert len(entries) == 1
            assert "value" not in entries[0]
            assert entries[0]["valueFrom"] == {
                "secretKeyRef": {"name": "s3-keys", "key": key}
            }

    def test_set_never_renders_a_literal_even_if_literals_are_also_given(self) -> None:
        raw = _raw(*_AWS_STATIC, *_EXISTING, *_LITERALS)
        assert SENTINEL_AK not in raw and SENTINEL_SK not in raw
        env = _env(_render(*_AWS_STATIC, *_EXISTING, *_LITERALS))
        assert all("value" not in e for e in _named(env, _AK) + _named(env, _SK))

    def test_default_key_names_when_only_the_secret_name_is_given(self) -> None:
        env = _env(
            _render(*_AWS_STATIC, "--set", "objectStorage.aws.existingSecret=s3")
        )
        assert _named(env, _AK)[0]["valueFrom"]["secretKeyRef"] == {
            "name": "s3",
            "key": "access-key-id",
        }
        assert (
            _named(env, _SK)[0]["valueFrom"]["secretKeyRef"]["key"]
            == "secret-access-key"
        )

    def test_static_keys_without_literals_or_secret_still_fail_closed(self) -> None:
        result = _run(CHART_DIR, _AWS_STATIC)
        assert result.returncode != 0
        assert "existingSecret" in result.stderr

    def test_irsa_emits_neither_env_even_with_a_secret_name(self) -> None:
        env = _env(_render(*_AWS, "--set", "objectStorage.aws.existingSecret=s3-keys"))
        assert _named(env, _AK) == [] and _named(env, _SK) == []

    def test_neuter_render_the_literal_as_well(self, tmp_path: Path) -> None:
        chart = _copy_chart(tmp_path)
        dep = chart / "templates/memory-server/deployment.yaml"
        text = dep.read_text()
        anchor = "{{- if .Values.objectStorage.aws.existingSecret }}"
        assert anchor in text
        dep.write_text(text.replace(anchor, "{{- if false }}"))
        result = _run(chart, (*_AWS_STATIC, *_EXISTING, *_LITERALS))
        assert result.returncode == 0, result.stderr
        assert SENTINEL_AK in result.stdout, "the neutered chart renders the literal"


# ----------------------------------------------------------------------- P5
def _realm(args: tuple[str, ...] = (), chart: Path = CHART_DIR) -> dict[str, Any]:
    docs = _render(*args, chart=chart)
    cm = next(
        d
        for d in docs
        if d.get("kind") == "ConfigMap"
        and d["metadata"]["name"].endswith("keycloak-realm")
    )
    return json.loads(cm["data"]["realm.json"])


class TestP5NoDefaultCredentials:
    def test_default_render_has_users_but_none_with_a_credential(self) -> None:
        users = _realm()["users"]
        assert users, "positive control: the realm seeds at least one user"
        assert [u["username"] for u in users if u.get("credentials")] == []

    def test_no_password_value_anywhere_in_the_default_realm(self) -> None:
        text = json.dumps(_realm())
        assert '"credentials"' not in text

    def test_a_stale_opt_in_value_has_no_effect(self) -> None:
        """The removed ``keycloak.seededUser.temporaryPassword`` value is inert."""
        realm = _realm(("--set", "keycloak.seededUser.temporaryPassword=op-chosen-1"))
        assert [u for u in realm["users"] if u.get("credentials")] == []
        assert "op-chosen-1" not in json.dumps(realm)

    def test_neuter_restore_the_block(self, tmp_path: Path) -> None:
        chart = _copy_chart(tmp_path)
        f = chart / "files/realm-audittrace.json"
        text = f.read_text()
        anchor = '      "email": "lde.sousa@gmail.com",\n'
        assert text.count(anchor) == 1
        block = (
            '      "credentials": [{"type": "password", "value": "x", '
            '"temporary": true}],\n'
        )
        f.write_text(text.replace(anchor, anchor + block))
        users = _realm(chart=chart)["users"]
        assert [u["username"] for u in users if u.get("credentials")], (
            "the restored block puts a credential back, so the default test is falsifiable"
        )


class TestP5DocsStateTheTruth:
    """The guide, ADR-032 and the README say a fresh install seeds no password."""

    def test_guide_distinguishes_chart_from_compose_default(self) -> None:
        text = (REPO_ROOT / "docs/guides/oauth2-device-flow-user-guide.md").read_text()
        assert "no password" in text and "Keycloak admin console" in text
        assert "temporaryPassword" not in text
        assert "AUDITTRACE_HUMAN_TEMP_PASSWORD" in text

    def test_adr_032_carries_a_dated_addendum_by_addition(self) -> None:
        text = (REPO_ROOT / "docs/ADR-032-oauth2-device-flow.md").read_text()
        assert (
            "## Addendum (2026-12-02): no shipped file carries a default password"
            in text
        )
        # the original caveat is still there (added to, not rewritten)
        assert "Shipped temporary password in realm JSON" in text

    def test_readme_says_how_the_first_password_is_set(self) -> None:
        text = (REPO_ROOT / "README.md").read_text()
        assert "WITHOUT a password" in text and "Keycloak admin console" in text
        assert "AUDITTRACE_HUMAN_TEMP_PASSWORD" in text
