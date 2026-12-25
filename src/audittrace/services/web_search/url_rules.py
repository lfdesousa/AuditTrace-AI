"""The URL rules of spec 5.1, in order. Each refusal is a ``fetch`` code; nothing is
contacted. The read policy decides rule 5 (``hosts``: ``["*"]`` or exact names)."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection
from urllib.parse import urlsplit

from audittrace.services.web_search.url_target import UrlTarget

_DEFAULT_PORTS = {"https": 443, "http": 80}
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _is_dns_name(host: str) -> bool:
    """A canonical DNS name: LDH labels, and a last label that is not purely numeric (a bare
    integer, a hex or an octal form is not a name a resolver may reinterpret)."""
    labels = host.split(".")
    return (
        0 < len(host) <= 253
        and all(_LABEL.match(label) for label in labels)
        and not labels[-1].isdigit()
    )


def check_url(
    url: str, hosts: Collection[str], *, allow_http: bool
) -> tuple[UrlTarget | None, str | None]:
    """``(target, None)`` when the URL may be contacted, else ``(None, refusal code)``."""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme != "https" and not (allow_http and scheme == "http"):
            return None, "refused_scheme"
        port = parts.port
        host = parts.hostname or ""
        userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        return None, "refused_url"
    if userinfo or not host:
        return None, "refused_url"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _is_dns_name(host):
            return None, "refused_url"
    else:
        return None, "refused_address"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        return None, "refused_port"
    if "*" not in hosts and host not in hosts:
        return None, "refused_host"
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return UrlTarget(scheme, host, _DEFAULT_PORTS[scheme], target), None
