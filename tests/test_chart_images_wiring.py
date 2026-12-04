"""W-IMG-3: the chart can turn the audited image route on, and is dark by default.

The server's ``POST /v1/images/generations`` (config.py ``images_*``) answers an
explicit 501 until ``AUDITTRACE_IMAGES_URL`` / ``_ROUTES`` are set. Before this wiring the
chart rendered none of the ``AUDITTRACE_IMAGES_*`` env, so no Helm install could turn
the route on. Guards, each with a neuter that must redden it:

* default (``images.enabled=false``) renders NO ``AUDITTRACE_IMAGE*`` env on either pod
  (neuter: drop the ``if .Values.images.enabled`` wrapper);
* enabled renders the URL, valid-JSON routes and the limits (neuter: delete the
  ``AUDITTRACE_IMAGES_ROUTES`` entry);
* keys come ONLY from ``secretKeyRef`` and never inline, in the default key and in every
  route key (neuter: render ``value:`` from a literal);
* the tool timeout outlasts the BFF's budget (read from ``bff.config.Settings``) and the
  server's 90 s sits below it (neuter: change a default in ``values.yaml`` or the BFF's
  ``orchestrator_timeout_seconds``);
* ``ENDPOINTS`` is ``custom,agents`` only when images are enabled, ``custom`` otherwise
  (neuter: hard-code either value in ``deployment-librechat.yaml``);
* enabling without any upstream, or route keys without a Secret, fails the render
  (neuter: delete either ``fail``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest
import yaml

import bff.config
from tests.test_console_k3s_guards import _LINT_SECRETS, CHART_DIR, NAMESPACE, RELEASE

_HOSTS = [
    "--set",
    "externalLLM.host=llm.test.invalid",
    "--set",
    "observability.external.langfuseHost=langfuse.test.invalid",
    "--set",
    "observability.external.tempoHost=tempo.test.invalid",
    "--set",
    "observability.external.lokiHost=loki.test.invalid",
]
_ENABLE = [
    "--set",
    "images.enabled=true",
    "--set",
    "images.url=https://images.test.invalid/v1",
    "--set",
    "images.apiKey.secretName=images-upstream",
]
_ROUTES = json.dumps(
    {
        "flux": {
            "base_url": "https://r.test.invalid/v1",
            "api_key_env": "IMAGES_FLUX_KEY",
        }
    }
)


def _helm(*extra: str) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    assert helm is not None, "helm CLI not on PATH: the chart render tests need it"
    return subprocess.run(
        [
            helm,
            "template",
            RELEASE,
            str(CHART_DIR),
            "-n",
            NAMESPACE,
            "--set",
            "console.enabled=true",
            *_LINT_SECRETS,
            *_HOSTS,
            *extra,
        ],
        capture_output=True,
        text=True,
    )


def _render(*extra: str) -> list[dict[str, Any]]:
    result = _helm(*extra)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def _env(docs: list[dict[str, Any]], container: str) -> dict[str, dict[str, Any]]:
    """Env entries of the named container in the one Deployment that has it."""
    found: list[dict[str, dict[str, Any]]] = []
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        for c in doc["spec"]["template"]["spec"]["containers"]:
            if c["name"] == container:
                found.append({e["name"]: e for e in c.get("env", [])})
    assert len(found) == 1, f"expected exactly one {container!r} container"
    return found[0]


def _both(docs: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    return _env(docs, "memory-server"), _env(docs, "librechat")


def _image_env(env: dict[str, Any]) -> list[str]:
    return sorted(n for n in env if n.startswith("AUDITTRACE_IMAGE"))


class TestDefaultIsDark:
    def test_no_image_env_on_either_pod(self) -> None:
        server, console = _both(_render())
        assert _image_env(server) == []
        assert _image_env(console) == []

    def test_no_image_env_anywhere_in_the_render(self) -> None:
        result = _helm()
        assert result.returncode == 0, result.stderr
        assert "AUDITTRACE_IMAGE" not in result.stdout

    def test_default_values_are_disabled_and_keyless(self) -> None:
        values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())["images"]
        assert values["enabled"] is False
        assert values["apiKey"]["secretName"] == ""
        assert values["url"] == ""


class TestEnabledRendersTheServerSide:
    def test_url_routes_and_limits(self) -> None:
        server, _ = _both(_render(*_ENABLE, "--set-json", f"images.routes={_ROUTES}"))
        assert server["AUDITTRACE_IMAGES_URL"]["value"] == (
            "https://images.test.invalid/v1"
        )
        assert json.loads(server["AUDITTRACE_IMAGES_ROUTES"]["value"]) == json.loads(
            _ROUTES
        )
        assert json.loads(server["AUDITTRACE_IMAGES_ALLOWED_SIZES"]["value"]) == [
            "1024x1024"
        ]
        # Integers render as integers, never 1.6e+07.
        assert server["AUDITTRACE_IMAGES_MAX_RESPONSE_BYTES"]["value"] == "16000000"
        assert server["AUDITTRACE_IMAGES_MAX_N"]["value"] == "1"
        assert server["AUDITTRACE_IMAGES_MAX_PROMPT_CHARS"]["value"] == "2000"
        assert server["AUDITTRACE_IMAGES_UPSTREAM_TIMEOUT_S"]["value"] == "90"

    def test_routes_default_is_a_valid_empty_object(self) -> None:
        server, _ = _both(_render(*_ENABLE))
        assert json.loads(server["AUDITTRACE_IMAGES_ROUTES"]["value"]) == {}

    def test_default_render_of_server_limits_matches_config_defaults(self) -> None:
        from audittrace.config import Settings

        server, _ = _both(_render(*_ENABLE))
        s = Settings()
        assert int(server["AUDITTRACE_IMAGES_MAX_N"]["value"]) == s.images_max_n
        assert (
            int(server["AUDITTRACE_IMAGES_MAX_PROMPT_CHARS"]["value"])
            == s.images_max_prompt_chars
        )
        assert (
            float(server["AUDITTRACE_IMAGES_UPSTREAM_TIMEOUT_S"]["value"])
            == s.images_upstream_timeout_s
        )
        assert (
            int(server["AUDITTRACE_IMAGES_MAX_RESPONSE_BYTES"]["value"])
            == s.images_max_response_bytes
        )
        assert (
            json.loads(server["AUDITTRACE_IMAGES_ALLOWED_SIZES"]["value"])
            == s.images_allowed_sizes
        )


class TestKeysComeOnlyFromASecret:
    def test_default_and_route_keys_are_secret_key_refs(self) -> None:
        server, _ = _both(
            _render(
                *_ENABLE,
                "--set-json",
                f"images.routes={_ROUTES}",
                "--set",
                "images.routeKeys.IMAGES_FLUX_KEY=flux-key",
            )
        )
        for name, key in (
            ("AUDITTRACE_IMAGES_API_KEY", "images-api-key"),
            ("IMAGES_FLUX_KEY", "flux-key"),
        ):
            entry = server[name]
            assert "value" not in entry
            assert entry["valueFrom"]["secretKeyRef"] == {
                "name": "images-upstream",
                "key": key,
            }

    def test_no_secret_means_no_key_env(self) -> None:
        server, _ = _both(
            _render("--set", "images.enabled=true", "--set", "images.url=https://u/v1")
        )
        assert "AUDITTRACE_IMAGES_API_KEY" not in server

    def test_a_literal_key_value_has_nowhere_to_go(self) -> None:
        # There is no values key for a literal; setting one must not reach the render.
        sentinel = "sk-literal-sentinel-0123456789"
        result = _helm(*_ENABLE, "--set", f"images.apiKey.value={sentinel}")
        assert result.returncode == 0, result.stderr
        assert sentinel not in result.stdout


class TestConsoleSide:
    def test_tool_env_rendered_only_when_enabled(self) -> None:
        _, console = _both(_render(*_ENABLE))
        assert console["AUDITTRACE_IMAGE_MODEL"]["value"] == "flux"
        assert console["AUDITTRACE_IMAGE_SIZE"]["value"] == "1024x1024"
        assert console["AUDITTRACE_IMAGE_TIMEOUT_MS"]["value"] == "130000"

    def test_overrides_reach_the_pod(self) -> None:
        _, console = _both(
            _render(
                *_ENABLE,
                "--set",
                "images.model=other",
                "--set",
                "images.size=512x512",
                "--set",
                "images.toolTimeoutMs=140000",
            )
        )
        assert console["AUDITTRACE_IMAGE_MODEL"]["value"] == "other"
        assert console["AUDITTRACE_IMAGE_SIZE"]["value"] == "512x512"
        assert console["AUDITTRACE_IMAGE_TIMEOUT_MS"]["value"] == "140000"

    def test_timeouts_nest_server_below_bff_below_tool(self) -> None:
        server, console = _both(_render(*_ENABLE))
        server_s = float(server["AUDITTRACE_IMAGES_UPSTREAM_TIMEOUT_S"]["value"])
        tool_s = int(console["AUDITTRACE_IMAGE_TIMEOUT_MS"]["value"]) / 1000
        # The BFF budget is read from the BFF's own Settings default, never a literal:
        # a literal kept this leg green with the subject broken (r1 B2).
        bff_s = bff.config.Settings.model_fields["orchestrator_timeout_seconds"].default
        assert server_s < bff_s < tool_s

    def test_endpoints_include_agents_only_when_images_enabled(self) -> None:
        """B1: the agentsOnly tool needs the `agents` endpoint in the console."""
        _, on = _both(_render(*_ENABLE))
        _, off = _both(_render())
        assert on["ENDPOINTS"]["value"] == "custom,agents"
        assert off["ENDPOINTS"]["value"] == "custom"


class TestFailClosed:
    def test_enabled_without_any_upstream_fails(self) -> None:
        result = _helm("--set", "images.enabled=true")
        assert result.returncode != 0
        assert "images.url or images.routes" in result.stderr

    def test_route_keys_without_a_secret_fail(self) -> None:
        result = _helm(
            "--set",
            "images.enabled=true",
            "--set",
            "images.url=https://u/v1",
            "--set",
            "images.routeKeys.IMAGES_FLUX_KEY=k",
        )
        assert result.returncode != 0
        assert "images.apiKey.secretName" in result.stderr

    @pytest.mark.parametrize("flag", ["images.url=", "images.routes={}"])
    def test_disabled_never_fails_whatever_else_is_set(self, flag: str) -> None:
        assert _render("--set", flag)
