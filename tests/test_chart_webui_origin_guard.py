"""Install-time guard: the hosted curator page origin must equal Keycloak's public origin (#510).

The page signs in on its own origin (``location.origin``); Keycloak sets its session cookie on that
host but posts the login form to ``keycloak.hostnameUrl``. Two different origins mean
``LOGIN_ERROR cookie_not_found``, so the chart refuses to render them. Each test fails when the
guard in ``audittrace.webuiOrigin`` is removed (falsifiability).
"""

from __future__ import annotations

import pytest

from tests.test_chart_rendering import _render

ORIGIN = "https://a.example:30952"


def _args(public: str, hostname: str | None, *, enabled: bool = True) -> list[str]:
    args = [
        "--set",
        f"webui.enabled={'true' if enabled else 'false'}",
        "--set",
        f"webui.publicOrigin={public}",
        "--set",
        "console.enabled=true",
    ]
    if hostname is not None:
        args += ["--set", f"keycloak.hostnameUrl={hostname}"]
    return args


@pytest.mark.parametrize(
    ("public", "hostname"),
    [
        (ORIGIN, "https://b.example:30952"),  # different host
        ("https://a.example", ORIGIN),  # same host, different port
        (ORIGIN, "https://a.example"),  # same host, port dropped
        ("https://a.example:30952", "http://a.example:30952"),  # scheme differs
    ],
)
def test_different_origins_fail_naming_both(public: str, hostname: str) -> None:
    with pytest.raises(AssertionError) as info:
        _render(_args(public, hostname))
    text = str(info.value)
    assert "must be the same origin as keycloak.hostnameUrl" in text
    assert public in text
    assert hostname in text


@pytest.mark.parametrize(
    "hostname",
    [
        ORIGIN,
        ORIGIN + "/",
        ORIGIN + "/auth",
        "https://A.Example:30952/auth/",  # host case-insensitive
    ],
)
def test_equal_origin_renders_ignoring_path_and_case(hostname: str) -> None:
    assert "audittrace-curator" in _render(_args(ORIGIN, hostname))


def test_non_http_hostname_url_is_rejected() -> None:
    with pytest.raises(AssertionError) as info:
        _render(_args(ORIGIN, "ftp://a.example:30952"))
    assert "keycloak.hostnameUrl" in str(info.value)


def test_disabled_webui_skips_the_check() -> None:
    _render(_args(ORIGIN, "https://b.example:30952", enabled=False))
