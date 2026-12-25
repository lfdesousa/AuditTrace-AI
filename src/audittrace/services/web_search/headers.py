"""The one fixed identity of every outbound web-search request (provider call and page
fetch): a fixed ``User-Agent`` and an identity ``Accept-Encoding``. Nothing of the caller,
the session or the trace ever goes out (ADDENDUM-1 B1)."""

from __future__ import annotations

USER_AGENT = "AuditTrace-WebSearch/1.0"
ACCEPT_ENCODING = "identity"


def base_headers(accept: str) -> dict[str, str]:
    return {
        "Accept": accept,
        "Accept-Encoding": ACCEPT_ENCODING,
        "User-Agent": USER_AGENT,
    }
